from abc import abstractmethod
from datetime import timedelta
import json
from django.contrib.auth.models import Permission
import jwt
import pytest
import time_machine
import re
import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.gis.geos import Point, MultiPolygon, Polygon
from django.core.cache import cache
from django.db import connection
from django.utils import timezone
from django.utils.module_loading import import_string
from django.test.utils import CaptureQueriesContext

from fcm_django.models import DeviceType

from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from rest_framework_simplejwt.settings import api_settings

from mosquito_alert.devices.models import Device, MobileApp
from mosquito_alert.identification_tasks.models import (
    ExpertReportAnnotation,
    IdentificationTask,
    PhotoPrediction,
)
from mosquito_alert.identification_tasks.tests.factories import (
    IdentificationTaskFactory,
    ExpertReportAnnotationFactory,
)
from mosquito_alert.geo.tests.factories import CountryFactory, NutsEuropeFactory
from mosquito_alert.geo.tests.fuzzy import FuzzyGriddedPolygon
from mosquito_alert.notifications.models import (
    Notification,
    NotificationRecipient,
)
from mosquito_alert.reports.models import Report
from mosquito_alert.reports.tests.factories import (
    ReportFactory,
    ObservationReportFactory,
    BiteReportFactory,
    BreedingSiteReportFactory,
    PhotoFactory,
)
from mosquito_alert.users.models import TigaUser, UserStat
from mosquito_alert.users.tests.factories import TigaUserFactory
from mosquito_alert.workspaces.models import WorkspaceMembership
from mosquito_alert.workspaces.tests.factories import (
    WorkspaceFactory,
    WorkspaceCollaborationGroupFactory,
)

from mosquito_alert.api.v1.tests.clients import AppAPIClient
from mosquito_alert.api.v1.tests.factories import (
    create_boundary_contains_point,
)
from mosquito_alert.api.v1.tests.integration.identification_tasks.predictions.factories import (
    create_photo_prediction,
)

from .utils import grant_permission_to_user

User = get_user_model()

# TODO: automatic user subscription on new report.


@pytest.mark.django_db
class BaseReportTest:
    queryset = None
    POST_FORMAT = "json"

    _common_post_data = {
        "created_at": "2024-01-01T00:00:00Z",
        "sent_at": "2024-01-01T00:30:00Z",
        "location": {
            "source": "auto",
            "point": {
                "latitude": 0,
                "longitude": 0,
            },
        },
    }

    @pytest.fixture
    def data_create_request(self):
        return self._common_post_data

    @pytest.fixture
    def api_client(self, user):
        api_client = APIClient()
        api_client.force_login(user=user)

        return api_client

    @abstractmethod
    def report_object(self):
        raise NotImplementedError

    @property
    @abstractmethod
    def endpoint(self):
        raise NotImplementedError

    @property
    @abstractmethod
    def factory_cls(self):
        raise NotImplementedError

    def test_package_is_set_on_report_create(self, app_user, data_create_request):
        if self.POST_FORMAT == "multipart":
            pytest.skip("Skipping test for multipart format")

        # Testing here due its a field taken from the JWT token
        app_user.locale = "es"
        app_user.save()
        app_api_client = AppAPIClient(
            device=Device.objects.create(
                user=app_user,
                device_id="unique_device_id",
                mobile_app=MobileApp.objects.create(
                    package_name="testapp", package_version="1.2.3+4567"
                ),
            )
        )
        app_api_client.force_login(user=app_user)

        response = app_api_client.post(
            self.endpoint,
            data={
                **data_create_request,
            },
            format=self.POST_FORMAT,
        )
        assert response.status_code == status.HTTP_201_CREATED
        report = self.queryset.get(pk=response.data.get("uuid"))

        assert report.package_name == "testapp"
        assert (
            report.package_version == 102
        )  # NOTE: only major and minor version are considered.
        assert report.app_language == "es"

    def test_device_is_set_on_report_create(self, app_user, data_create_request):
        if self.POST_FORMAT == "multipart":
            pytest.skip("Skipping test for multipart format")

        # Testing here due its a field taken from the JWT token
        app_api_client = AppAPIClient(
            device=Device.objects.create(
                user=app_user,
                device_id="unique_device_id",
                manufacturer="test_make",
                model="test_model",
                os_name="testOs",
                os_version="testv123",
                os_locale="es",
            )
        )
        app_api_client.force_login(user=app_user)

        response = app_api_client.post(
            self.endpoint,
            data={
                **data_create_request,
            },
            format=self.POST_FORMAT,
        )

        assert response.status_code == status.HTTP_201_CREATED

        report = self.queryset.get(pk=response.data.get("uuid"))

        assert report.device_manufacturer == "test_make"
        assert report.device_model == "test_model"
        assert report.os == "testOs"
        assert report.os_version == "testv123"
        assert report.os_language == "es"

    def test_delete_method_performs_soft_delete(self, app_api_client, report_object):
        # Delete
        response = app_api_client.delete(self.endpoint + f"{report_object.pk}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT

        report = self.queryset.get(pk=report_object.pk)
        assert report.deleted

    @pytest.mark.parametrize("is_owner", [True, False])
    def test_user_can_see_note_if_owner(
        self, app_user, app_api_client, report_object, is_owner
    ):
        report_object.note = "This is a private note."
        if is_owner:
            report_object.user = app_user
        else:
            another_app_user = TigaUserFactory()
            report_object.user = another_app_user
            report_object.published_at = report_object.server_upload_time
        report_object.save()

        response = app_api_client.get(self.endpoint + f"{report_object.pk}/")
        assert response.status_code == status.HTTP_200_OK
        if is_owner:
            assert response.data["note"] == "This is a private note."
        else:
            assert response.data["note"] is None

    def test_anonymous_user_can_not_see_note(self, app_api_client, report_object):
        report_object.note = "This is a private note."
        report_object.published_at = report_object.server_upload_time
        report_object.save()

        app_api_client.logout()

        response = app_api_client.get(self.endpoint + f"{report_object.pk}/")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["note"] is None

    def test_filter_boundary_uuid(
        self, app_api_client, report_object, use_test_cache_backend
    ):
        boundary = create_boundary_contains_point(point=report_object.point)
        response = app_api_client.get(self.endpoint + f"?boundary_uuid={boundary.uuid}")
        assert response.status_code == status.HTTP_200_OK
        assert len(response.data["results"]) == 1
        assert response.data["results"][0]["uuid"] == str(report_object.pk)

    def test_filter_boundary_uuid_raise_400_if_boundary_not_exist(self, app_api_client):
        response = app_api_client.get(
            self.endpoint + "?boundary_uuid=00000000-0000-0000-0000-000000000000"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.parametrize(
        "endpoint_suffix, latitude_getter, longitude_getter",
        [
            (
                "",
                lambda response: response.data["results"][0]["location"]["point"][
                    "latitude"
                ],
                lambda response: response.data["results"][0]["location"]["point"][
                    "longitude"
                ],
            ),
            (
                "geo/",
                lambda response: response.data[0]["point"]["latitude"],
                lambda response: response.data[0]["point"]["longitude"],
            ),
        ],
    )
    def test_set_geo_precision_query_param(
        self,
        app_api_client,
        report_object,
        endpoint_suffix,
        latitude_getter,
        longitude_getter,
    ):
        geo_precision = 1
        assert report_object.point.x != round(report_object.point.x, geo_precision)
        assert report_object.point.y != round(report_object.point.y, geo_precision)
        response = app_api_client.get(
            self.endpoint + f"{endpoint_suffix}" + f"?geo_precision={geo_precision}"
        )
        assert response.status_code == status.HTTP_200_OK
        assert latitude_getter(response) == round(report_object.point.y, geo_precision)
        assert longitude_getter(response) == round(report_object.point.x, geo_precision)

    def test_geo_json_response_schema_type(self, app_api_client):
        response = app_api_client.get(
            self.endpoint + "geo/", headers={"Accept": "application/geo+json"}
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.content_type == "application/geo+json"

    def test_csv_response_is_streaming(self, app_api_client, report_object):
        response = app_api_client.get(self.endpoint + "?format=csv")
        assert response.status_code == status.HTTP_200_OK
        assert response["Content-Type"] == "text/csv"
        content_disposition = response.get("Content-Disposition", "")
        assert re.search(r'attachment;\s*filename="?.+\.csv"?', content_disposition)
        first_chunk = next(response.streaming_content)
        assert first_chunk.startswith(b"") or b"," in first_chunk

    @pytest.mark.django_db(transaction=True)
    def test_csv_only_uses_one_query(self, app_api_client, report_object):
        with CaptureQueriesContext(connection) as queries:
            response = app_api_client.get(self.endpoint + "?format=csv")
            # Consume streaming content to trigger query
            list(response.streaming_content)

        assert len(queries) == 2  # user logged in, report query.

    def test_csv_response_does_not_include_tags(self, app_api_client, report_object):
        response = app_api_client.get(self.endpoint + "?format=csv")
        assert response.status_code == status.HTTP_200_OK
        first_chunk = next(response.streaming_content)
        # Ensure 'tags' is not in the header
        assert b"tags" not in first_chunk.lower()

    @pytest.mark.parametrize("is_member", [True, False])
    def test_user_from_workspace_can_see_unpublished(self, api_client, user, is_member):
        workspace = WorkspaceFactory()
        if is_member:
            workspace.members.add(user)

        obj = self.factory_cls(point=workspace.country.geom.point_on_surface)
        obj.published_at = None
        obj.save()

        another_workspace = WorkspaceFactory()
        another_obj = self.factory_cls(
            point=another_workspace.country.geom.point_on_surface
        )
        another_obj.published_at = None
        another_obj.save()

        # Test list
        response = api_client.get(self.endpoint)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["count"] == (1 if is_member else 0)
        if is_member:
            assert response.data["results"][0]["uuid"] == str(obj.pk)

        # Test retrieve
        response = api_client.get(self.endpoint + f"{obj.pk}/")
        assert response.status_code == (
            status.HTTP_200_OK if is_member else status.HTTP_404_NOT_FOUND
        )

    def test_user_from_workspace_subregion_can_see_unpublished_only_in_subregion(
        self, api_client, user
    ):
        area1 = FuzzyGriddedPolygon(srid=4326).fuzz()
        area2 = FuzzyGriddedPolygon(srid=4326).fuzz()

        assert not area1.intersects(area2)

        country = CountryFactory(geom=MultiPolygon(area1, area2))

        # Create subregion workspace for the country
        subregion_workspace = WorkspaceFactory(
            country=country, geom=MultiPolygon(area2)
        )
        subregion_workspace.members.add(user)

        # Create report in country (area1)
        obj_area1 = self.factory_cls(point=area1.point_on_surface)
        obj_area1.published_at = None
        obj_area1.save()

        # Create report in country (area2) -> workspace subregion
        obj_area2 = self.factory_cls(point=area2.point_on_surface)
        obj_area2.published_at = None
        obj_area2.save()

        # Test list
        response = api_client.get(self.endpoint)
        assert response.status_code == status.HTTP_200_OK
        assert response.data["count"] == 1
        assert response.data["results"][0]["uuid"] == str(obj_area2.pk)

        # Test retrieve for the object in the user's workspace
        response = api_client.get(self.endpoint + f"{obj_area2.pk}/")
        assert response.status_code == status.HTTP_200_OK

        # Test retrieve for the object in the different workspace
        response = api_client.get(self.endpoint + f"{obj_area1.pk}/")
        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestBiteAPI(BaseReportTest):
    endpoint = "/api/v1/bites/"
    queryset = Report.objects.filter(type=Report.TYPE_BITE)
    factory_cls = BiteReportFactory

    _common_post_data = BaseReportTest._common_post_data | {"counts": {"head": 1}}

    @pytest.fixture
    def report_object(self, app_user):
        return self.factory_cls(user=app_user)


class TestBreedingSiteAPI(BaseReportTest):
    endpoint = "/api/v1/breeding-sites/"
    queryset = Report.objects.filter(type=Report.TYPE_SITE)
    POST_FORMAT = "multipart"
    factory_cls = BreedingSiteReportFactory

    @pytest.fixture
    def report_object(self, app_user):
        return self.factory_cls(user=app_user)


class TestObservationAPI(BaseReportTest):
    endpoint = "/api/v1/observations/"
    queryset = Report.objects.filter(type=Report.TYPE_ADULT)
    POST_FORMAT = "multipart"
    factory_cls = ObservationReportFactory

    @pytest.fixture
    def report_object(self, app_user):
        return self.factory_cls(user=app_user)

    @pytest.mark.parametrize("is_published", [True, False])
    def test_observation_has_identification_only_if_published(
        self, app_api_client, is_published, identification_task
    ):
        observation = identification_task.report
        observation.published_at = timezone.now() if is_published else None
        observation.save()

        response = app_api_client.get(self.endpoint + f"{observation.pk}/")
        assert response.status_code == status.HTTP_200_OK
        assert (response.data["identification"] is None) != is_published

    def test_csv_response_does_not_include_photos(self, app_api_client, report_object):
        response = app_api_client.get(self.endpoint + "?format=csv")
        assert response.status_code == status.HTTP_200_OK
        first_chunk = next(response.streaming_content)
        # Ensure 'photos' is not in the header
        assert b"photos" not in first_chunk.lower()


@pytest.mark.django_db
class TestAreaStatsView:
    endpoint = "/api/v1/stats/areas/"

    def test_anonymous_user_cannot_access_stats_areas(self):
        response = APIClient().get(self.endpoint)

        assert response.status_code in (401, 403)

    def test_authenticated_user_without_workspace_cannot_access_stats_areas(self, user):
        client = APIClient()
        client.force_login(user)

        response = client.get(self.endpoint)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_authenticated_user_without_workspace_but_with_perm_can_access_stats_areas(
        self, user
    ):
        client = APIClient()
        client.force_login(user)
        user.user_permissions.add(
            Permission.objects.get(codename="view_report_stats_unrestricted")
        )

        response = client.get(self.endpoint)

        assert response.status_code == status.HTTP_200_OK

    def test_workspace_member_receives_nested_accessible_stats_areas(self, user):
        country = CountryFactory(
            iso2_code="ZZ", iso3_code="ZZZ", name_engl="Stats test country"
        )
        workspace = country.workspaces.filter(geom__isnull=True).first()
        if workspace is None:
            workspace = WorkspaceFactory(country=country)
        workspace.members.add(user)

        nuts2 = NutsEuropeFactory(
            levl_code=2,
            fid="ZZ99",
            europecountry=country,
            name_latn="Stats test area",
        )
        nuts3 = NutsEuropeFactory(
            levl_code=3,
            fid="ZZ991",
            europecountry=country,
            name_latn="Stats test subarea",
        )

        client = APIClient()
        client.force_login(user)
        response = client.get(self.endpoint)

        assert response.status_code == status.HTTP_200_OK
        assert response.data == [
            {
                "key": "country:ZZ",
                "level": "country",
                "id": "ZZ",
                "code": "ZZZ",
                "name": "Stats test country",
                "is_member": True,
                "children": [
                    {
                        "key": f"nuts2:{nuts2.pk}",
                        "level": "nuts2",
                        "id": str(nuts2.pk),
                        "code": "ZZ99",
                        "name": "Stats test area",
                        "is_member": False,
                        "children": [
                            {
                                "key": f"nuts3:{nuts3.pk}",
                                "level": "nuts3",
                                "id": str(nuts3.pk),
                                "code": "ZZ991",
                                "name": "Stats test subarea",
                                "is_member": False,
                                "children": [],
                            }
                        ],
                    }
                ],
            }
        ]


@pytest.mark.django_db
class TestReportStatsView:
    endpoint = "/api/v1/stats/reports/?group_by=type"

    def test_anonymous_user_cannot_access_stats(self):
        response = APIClient().get(self.endpoint)

        assert response.status_code in (401, 403)

    def test_authenticated_user_without_area_access_is_denied(self, user, es_country):
        client = APIClient()
        client.force_login(user)

        response = client.get(self.endpoint + "&area=country:ES")

        assert response.status_code == 403

    def test_workspace_member_can_access_country_but_not_global_stats(
        self, user, es_country
    ):
        workspace = es_country.workspaces.filter(geom__isnull=True).first()
        if workspace is None:
            workspace = WorkspaceFactory(country=es_country)
        workspace.members.add(user)
        client = APIClient()
        client.force_login(user)

        global_response = client.get(self.endpoint)
        scoped_response = client.get(self.endpoint + "&area=country:ES")

        assert global_response.status_code == 403
        assert scoped_response.status_code == 200

    def test_superuser_can_access_global_stats(self, user):
        user.is_superuser = True
        user.save()
        client = APIClient()
        client.force_login(user)

        response = client.get(self.endpoint)

        assert response.status_code == 200

    def test_workspace_member_cannot_access_other_country(
        self, user, es_country, it_country
    ):
        workspace = es_country.workspaces.filter(geom__isnull=True).first()
        if workspace is None:
            workspace = WorkspaceFactory(country=es_country)
        workspace.members.add(user)
        client = APIClient()
        client.force_login(user)

        response = client.get(self.endpoint + f"&area=country:{it_country.iso2_code}")

        assert response.status_code == 403

    def test_workspace_member_can_access_subdivision(self, user, es_country):
        workspace = es_country.workspaces.filter(geom__isnull=True).first()
        if workspace is None:
            workspace = WorkspaceFactory(country=es_country)
        workspace.members.add(user)
        client = APIClient()
        client.force_login(user)

        subregion = NutsEuropeFactory(levl_code=2, europecountry=es_country)
        response = client.get(self.endpoint + f"&area=nuts2:{subregion.gid}")

        assert response.status_code == 200

    def test_list_aggregates_reports_and_caches_normalized_queries(
        self, user, use_test_cache_backend
    ):
        user.is_superuser = True
        user.save()
        api_client = APIClient()
        api_client.force_login(user)
        cache.clear()
        adult_reports = [
            ReportFactory(type=Report.TYPE_ADULT),
            ReportFactory(type=Report.TYPE_ADULT),
        ]
        ReportFactory(type=Report.TYPE_BITE)
        ReportFactory(type=Report.TYPE_ADULT, hide=True)
        unpublished_report = ReportFactory(type=Report.TYPE_ADULT)
        Report.objects.filter(pk=unpublished_report.pk).update(published_at=None)

        response = api_client.get(self.endpoint + "&type=adult,bite")

        assert response.status_code == status.HTTP_200_OK
        assert response.data == {
            "meta": {"group_by": ["type"], "area": None},
            "data": [
                {"type": "adult", "count": 2},
                {"type": "bite", "count": 1},
            ],
        }

        Report.objects.filter(pk=adult_reports[0].pk).update(
            hide=True, published_at=None
        )
        cached_response = api_client.get(self.endpoint + "&type=bite&type=adult")

        assert cached_response.status_code == status.HTTP_200_OK
        assert cached_response.data == response.data


@pytest.mark.django_db
class TestIdentificationTaskAPI:
    @classmethod
    def build_url(cls, identification_task):
        return f"/api/v1/identification-tasks/{identification_task.pk}/"

    @pytest.fixture
    def permitted_user(self, user):
        grant_permission_to_user(type="view", model_class=IdentificationTask, user=user)
        Token.objects.create(user=user)
        return user

    @pytest.fixture
    def api_client(self, user):
        api_client = APIClient()
        api_client.force_login(user=user)

        return api_client

    @pytest.mark.parametrize(
        "result_source, expect_null",
        [
            (IdentificationTask.ResultSource.AI, False),
            (IdentificationTask.ResultSource.EXPERT, False),
            (None, True),
        ],
    )
    def test_result(
        self,
        api_client,
        permitted_user,
        identification_task,
        result_source,
        expect_null,
    ):
        identification_task.result_source = result_source
        identification_task.save()

        response = api_client.get(
            self.build_url(identification_task=identification_task), format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        assert (response.data["result"] is None) == expect_null

    def test_result_characteristics(
        self, api_client, permitted_user, identification_task
    ):
        identification_task.result_source = IdentificationTask.ResultSource.EXPERT
        identification_task.sex = "female"
        identification_task.is_gravid = True
        identification_task.is_blood_fed = True
        identification_task.save()

        response = api_client.get(
            self.build_url(identification_task=identification_task), format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        characteristics = response.data["result"]["characteristics"]
        assert characteristics["sex"] == "female"
        assert characteristics["is_gravid"]
        assert characteristics["is_blood_fed"]

    def test_identification_task_can_be_retrieved_by_workspace_member_if_done_and_not_annotator(
        self, api_client, user, identification_task
    ):
        workspace = identification_task.country.workspaces.first()
        workspace.members.add(user)

        assert not identification_task.annotators.filter(pk=user.pk).exists()

        response = api_client.get(
            self.build_url(identification_task=identification_task), format="json"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

        identification_task.status = IdentificationTask.Status.DONE
        identification_task.save()

        response = api_client.get(
            self.build_url(identification_task=identification_task), format="json"
        )
        assert response.status_code == status.HTTP_200_OK


@pytest.mark.django_db
class TestAnnotatorNamesVisibility:
    @pytest.fixture
    def api_client(self, user):
        # View permission for everyone: only the visibility of the names is tested.
        for model_class in (IdentificationTask, ExpertReportAnnotation):
            grant_permission_to_user(type="view", model_class=model_class, user=user)
        api_client = APIClient()
        api_client.force_login(user=user)
        return api_client

    @pytest.fixture
    def annotation(self, identification_task, another_user):
        return ExpertReportAnnotationFactory(
            identification_task=identification_task, user=another_user
        )

    @staticmethod
    def get_usernames(api_client, annotation):
        """Username of the annotator in every endpoint where it is shown."""
        list_url = "/api/v1/identification-tasks/"
        task_url = f"{list_url}{annotation.identification_task_id}/"

        def get(url):
            response = api_client.get(url)
            assert response.status_code == status.HTTP_200_OK
            return response.data

        task_in_list = next(
            task
            for task in get(list_url)["results"]
            if str(task["observation"]["uuid"])
            == str(annotation.identification_task_id)
        )
        return {
            task_in_list["assignments"][0]["user"]["username"],
            get(task_url)["assignments"][0]["user"]["username"],
            get(f"{task_url}annotations/")["results"][0]["user"]["username"],
            get(f"{task_url}annotations/{annotation.pk}/")["user"]["username"],
        }

    @pytest.mark.parametrize(
        "role, can_view",
        [
            (None, False),
            (WorkspaceMembership.Role.MEMBER, False),
            (WorkspaceMembership.Role.ANNOTATOR, False),
            (WorkspaceMembership.Role.SUPERVISOR, True),
        ],
    )
    def test_role(self, api_client, user, annotation, role, can_view):
        if role:
            WorkspaceMembership.objects.create(
                user=user,
                workspace=annotation.identification_task.country.workspaces.first(),
                role=role,
            )

        assert self.get_usernames(api_client, annotation) == {
            annotation.user.username if can_view else "expert"
        }

    def test_reviewer(self, api_client, user, annotation):
        WorkspaceCollaborationGroupFactory(
            reviewers=[user],
            workspaces=[annotation.identification_task.country.workspaces.first()],
        )

        assert self.get_usernames(api_client, annotation) == {annotation.user.username}

    def test_supervisor_and_reviewer_of_other_workspaces(
        self, api_client, user, annotation
    ):
        other_workspace = WorkspaceFactory()
        WorkspaceMembership.objects.create(
            user=user,
            workspace=other_workspace,
            role=WorkspaceMembership.Role.SUPERVISOR,
        )
        WorkspaceCollaborationGroupFactory(
            reviewers=[user], workspaces=[other_workspace]
        )

        assert self.get_usernames(api_client, annotation) == {"expert"}

    def test_supervisor_in_same_collaboration_group(self, api_client, user, annotation):
        own_workspace = WorkspaceFactory()
        WorkspaceMembership.objects.create(
            user=user,
            workspace=own_workspace,
            role=WorkspaceMembership.Role.SUPERVISOR,
        )
        WorkspaceCollaborationGroupFactory(
            workspaces=[
                own_workspace,
                annotation.identification_task.country.workspaces.first(),
            ]
        )

        assert self.get_usernames(api_client, annotation) == {"expert"}

    def test_global_permission(self, api_client, user, annotation):
        grant_permission_to_user(type="view", model_class=UserStat, user=user)

        assert self.get_usernames(api_client, annotation) == {annotation.user.username}

    def test_report_without_point(self, api_client, user, annotation):
        WorkspaceMembership.objects.create(
            user=user,
            workspace=annotation.identification_task.country.workspaces.first(),
            role=WorkspaceMembership.Role.SUPERVISOR,
        )
        Report.objects.filter(pk=annotation.identification_task_id).update(point=None)

        assert self.get_usernames(api_client, annotation) == {annotation.user.username}

    def test_list_evaluates_each_task_separately(
        self, api_client, user, annotation, another_user
    ):
        WorkspaceMembership.objects.create(
            user=user,
            workspace=annotation.identification_task.country.workspaces.first(),
            role=WorkspaceMembership.Role.SUPERVISOR,
        )
        other_annotation = ExpertReportAnnotationFactory(
            identification_task=IdentificationTaskFactory(
                report__point=WorkspaceFactory().country.geom.point_on_surface
            ),
            user=another_user,
        )

        response = api_client.get("/api/v1/identification-tasks/")
        assert response.status_code == status.HTTP_200_OK
        usernames = {
            str(task["observation"]["uuid"]): task["assignments"][0]["user"]["username"]
            for task in response.data["results"]
        }
        assert usernames == {
            str(annotation.identification_task_id): another_user.username,
            str(other_annotation.identification_task_id): "expert",
        }


@pytest.mark.django_db
class TestIdentificationTaskPredictionAPI:
    @classmethod
    def build_url(cls, identification_task, photo_uuid: str = None):
        result = f"/api/v1/identification-tasks/{identification_task.pk}/predictions/"
        if photo_uuid:
            result += f"{photo_uuid}/"
        return result

    @pytest.fixture
    def permitted_user(self, user):
        grant_permission_to_user(type="change", model_class=PhotoPrediction, user=user)
        Token.objects.create(user=user)
        return user

    @pytest.fixture()
    def api_client(self, permitted_user):
        from rest_framework.test import APIClient

        client = APIClient()
        token = Token.objects.get(user=permitted_user)
        client.credentials(HTTP_AUTHORIZATION=f"Token {str(token)}")
        return client

    @pytest.mark.parametrize("is_decisive", [False, True])
    def test_is_decisive_False_does_not_set_identification_task(
        self, api_client, identification_task, is_decisive
    ):
        assert identification_task.result_source != IdentificationTask.ResultSource.AI

        photo = identification_task.photo
        _ = create_photo_prediction(photo=photo)

        response = api_client.patch(
            self.build_url(
                identification_task=identification_task, photo_uuid=photo.uuid
            ),
            data={"is_decisive": is_decisive},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        identification_task.refresh_from_db()
        assert (
            identification_task.result_source == IdentificationTask.ResultSource.AI
        ) == is_decisive
        assert identification_task.report.published == is_decisive

    def test_taxon_is_null(self, api_client, user, identification_task):
        photo = identification_task.photo
        photo_prediction = create_photo_prediction(photo=photo)
        PhotoPrediction.objects.filter(pk=photo_prediction.pk).update(taxon=None)

        grant_permission_to_user(type="view", model_class=PhotoPrediction, user=user)

        response = api_client.get(
            self.build_url(
                identification_task=identification_task, photo_uuid=photo.uuid
            ),
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data["taxon"] is None


@pytest.mark.django_db
class TestIdentificationTaskCapabilitiesAPI:
    @classmethod
    def build_url(cls, identification_task: IdentificationTask):
        return f"/api/v1/identification-tasks/{identification_task.pk}/capabilities/"

    @pytest.fixture
    def api_client(self, user):
        api_client = APIClient()
        api_client.force_login(user=user)
        return api_client

    def test_member_role_has_limited_capabilities(
        self, api_client, user, identification_task
    ):
        """Member can view capabilities but has no special permissions."""
        workspace = identification_task.country.workspaces.first()
        WorkspaceMembership.objects.create(
            user=user,
            workspace=workspace,
            role=WorkspaceMembership.Role.MEMBER,
        )

        response = api_client.get(
            self.build_url(identification_task=identification_task), format="json"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

        # Not mark identification task as done, so workspace members can see it but have no permissions.
        identification_task.status = IdentificationTask.Status.DONE
        identification_task.save()

        response = api_client.get(
            self.build_url(identification_task=identification_task), format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data["review"] is False
        assert response.data["annotate"] is False
        assert response.data["annotate_executive"] is False

    def test_annotator_role_can_annotate_identification_tasks(
        self, api_client, user, identification_task
    ):
        """Annotator can view capabilities and has annotate permission."""
        workspace = identification_task.country.workspaces.first()
        WorkspaceMembership.objects.create(
            user=user,
            workspace=workspace,
            role=WorkspaceMembership.Role.ANNOTATOR,
        )

        response = api_client.get(
            self.build_url(identification_task=identification_task), format="json"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

        # Assign identification task to the annotator, so they can see it and have annotate permission.
        identification_task.assign_to_user(user)
        identification_task.save()

        response = api_client.get(
            self.build_url(identification_task=identification_task), format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data["review"] is False
        assert response.data["annotate"] is True
        assert response.data["annotate_executive"] is False

    def test_reviewer_role_can_review_and_annotate(
        self, api_client, user, identification_task
    ):
        """Reviewer can view capabilities with review and annotate permissions."""
        workspace = identification_task.country.workspaces.first()
        WorkspaceCollaborationGroupFactory(
            reviewers=[user],
            workspaces=[workspace],
        )

        response = api_client.get(
            self.build_url(identification_task=identification_task), format="json"
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.data["review"] is True
        assert response.data["annotate"] is True
        assert response.data["annotate_executive"] is True


@pytest.mark.django_db
class TestTokenAPI:
    endpoint = "/api/v1/auth/token/"
    endpoint_refresh = endpoint + "refresh/"
    endpoint_verify = endpoint + "verify/"

    @pytest.fixture(
        params=[pytest.lazy_fixture("user"), pytest.lazy_fixture("app_user")]
    )
    def any_user(self, request):
        return request.param

    @time_machine.travel("2024-01-01 00:00:00", tick=False)
    def test_user_last_login_is_updated_on_token_create(
        self, any_user, user_password, client
    ):
        assert any_user.last_login is None

        response = client.post(
            self.endpoint,
            data={
                "username": any_user.username,
                "password": user_password,
            },
        )
        assert response.status_code == status.HTTP_200_OK

        any_user.refresh_from_db()
        assert any_user.last_login == timezone.now()

    @time_machine.travel("2024-01-01 00:00:00", tick=False)
    def test_access_token_expires_after_5_minutes(self, any_user):
        token_class = import_string(api_settings.TOKEN_OBTAIN_SERIALIZER).token_class
        token = token_class.for_user(any_user)

        assert (
            token.access_token.payload["exp"]
            == (timezone.now() + timedelta(minutes=5)).timestamp()
        )

    @time_machine.travel("2024-01-01 00:00:00", tick=False)
    def test_refresh_token_expires_after_1_day(self, any_user):
        token_class = import_string(api_settings.TOKEN_OBTAIN_SERIALIZER).token_class
        token = token_class.for_user(any_user)

        assert token.payload["exp"] == (timezone.now() + timedelta(days=1)).timestamp()

    def test_user_last_login_is_not_updated_on_token_refresh(self, any_user, client):
        token_class = import_string(api_settings.TOKEN_OBTAIN_SERIALIZER).token_class

        with time_machine.travel("2024-01-01 00:00:00", tick=False) as traveller:
            token = token_class.for_user(any_user)

            traveller.shift(token.access_token.lifetime + timedelta(seconds=1))

            response = client.post(
                self.endpoint_refresh,
                data={
                    "refresh": str(token),
                },
            )
            assert response.status_code == status.HTTP_200_OK
            any_user.refresh_from_db()

            assert any_user.last_login is None

    def test_jwt_token_includes_user_type_on_obtain(
        self, any_user, user_password, client
    ):
        response = client.post(
            self.endpoint,
            data={
                "username": any_user.username,
                "password": user_password,
            },
        )
        assert response.status_code == status.HTTP_200_OK

        token = response.json()["access"]
        decoded = jwt.decode(
            token,
            algorithms=["HS256"],
            key="dummy_secretkey",  # get from config.settings.test.SECRET_KEY
        )
        assert "user_type" in decoded
        expected_user_type = (
            "mobile_only" if isinstance(any_user, TigaUser) else "regular"
        )
        if isinstance(any_user, (TigaUser, User)):
            assert decoded["user_type"] == expected_user_type
        else:
            raise ValueError("Invalid user type")

    def test_jwt_token_includes_user_type_on_refresh(
        self, any_user, user_password, client
    ):
        token_class = import_string(api_settings.TOKEN_OBTAIN_SERIALIZER).token_class

        with time_machine.travel("2024-01-01 00:00:00", tick=False) as traveller:
            token = token_class.for_user(any_user)

            traveller.shift(token.access_token.lifetime + timedelta(seconds=1))

            response = client.post(
                self.endpoint_refresh,
                data={
                    "refresh": str(token),
                },
            )
            assert response.status_code == status.HTTP_200_OK
            token = response.json()["access"]
            decoded = jwt.decode(
                token,
                algorithms=["HS256"],
                key="dummy_secretkey",  # get from config.settings.test.SECRET_KEY
            )
            assert "user_type" in decoded
            expected_user_type = (
                "mobile_only" if isinstance(any_user, TigaUser) else "regular"
            )
            if isinstance(any_user, (TigaUser, User)):
                assert decoded["user_type"] == expected_user_type
            else:
                raise ValueError("Invalid user type")

    def test_jwt_token_includes_device_id_only_for_tigauser(
        self, any_user, user_password, client
    ):
        response = client.post(
            self.endpoint,
            data={
                "username": any_user.username,
                "password": user_password,
                "device_id": "unique_id_for_device",
            },
        )
        assert response.status_code == status.HTTP_200_OK

        token = response.json()["access"]
        decoded = jwt.decode(
            token,
            algorithms=["HS256"],
            key="dummy_secretkey",  # get from config.settings.test.SECRET_KEY
        )
        assert ("device_id" in decoded) == isinstance(any_user, TigaUser)
        if isinstance(any_user, TigaUser):
            # Check that the device_id is included in the token
            assert decoded["device_id"] == "unique_id_for_device"

    @pytest.mark.parametrize("extra_data", [{}, {"device_id": ""}])
    def test_device_is_not_created(self, any_user, user_password, client, extra_data):
        assert Device.objects.all().count() == 0

        response = client.post(
            self.endpoint,
            data={
                "username": any_user.username,
                "password": user_password,
            }
            | extra_data,
        )
        assert response.status_code == status.HTTP_200_OK

        assert Device.objects.all().count() == 0

    @time_machine.travel("2024-01-01 00:00:00", tick=False)
    def test_device_is_created_if_not_exist_on_login(
        self, any_user, user_password, client
    ):
        assert Device.objects.all().count() == 0

        response = client.post(
            self.endpoint,
            data={
                "username": any_user.username,
                "password": user_password,
                "device_id": "unique_id_for_device",
            },
        )
        assert response.status_code == status.HTTP_200_OK

        if isinstance(any_user, TigaUser):
            device = Device.objects.get(user=any_user, device_id="unique_id_for_device")
            assert device.type is None
            assert device.date_created == timezone.now()
            assert device.last_login == timezone.now()
        else:
            assert Device.objects.all().count() == 0

    def test_device_last_login_is_updated_on_token_create(
        self, app_user, user_password, client
    ):
        device = Device.objects.create(user=app_user, device_id="unique_id_for_device")
        assert device.last_login is None
        assert device.date_created is not None
        date_created = device.date_created

        with time_machine.travel("2024-01-01 00:00:00", tick=False):
            response = client.post(
                self.endpoint,
                data={
                    "username": app_user.username,
                    "password": user_password,
                    "device_id": "unique_id_for_device",
                },
            )
            assert response.status_code == status.HTTP_200_OK

            device.refresh_from_db()
            assert device.last_login == timezone.now()
            assert device.date_created == date_created

    def test_jwt_token_includes_device_id_after_refresh(
        self, any_user, user_password, client
    ):
        response = client.post(
            self.endpoint,
            data={
                "username": any_user.username,
                "password": user_password,
                "device_id": "unique_id_for_device",
            },
        )
        assert response.status_code == status.HTTP_200_OK

        refresh_token = response.json()["refresh"]

        response = client.post(
            self.endpoint_refresh,
            data={
                "refresh": str(refresh_token),
            },
        )
        assert response.status_code == status.HTTP_200_OK

        token = response.json()["access"]
        decoded = jwt.decode(
            token,
            algorithms=["HS256"],
            key="dummy_secretkey",  # get from config.settings.test.SECRET_KEY
        )
        assert ("device_id" in decoded) == isinstance(any_user, TigaUser)
        if isinstance(any_user, TigaUser):
            # Check that the device_id is included in the token
            assert decoded["device_id"] == "unique_id_for_device"

    def test_device_last_login_is_not_updated_on_token_refresh(
        self, app_user, user_password, client
    ):
        device = Device.objects.create(user=app_user, device_id="unique_id_for_device")

        with time_machine.travel("2024-01-01 00:00:00", tick=False) as traveller:
            response = client.post(
                self.endpoint,
                data={
                    "username": app_user.username,
                    "password": user_password,
                    "device_id": "unique_id_for_device",
                },
            )
            assert response.status_code == status.HTTP_200_OK
            refresh_token = response.json()["refresh"]

            device.refresh_from_db()
            last_login = device.last_login
            assert last_login == timezone.now()

            traveller.shift(timedelta(seconds=30))

            response = client.post(
                self.endpoint_refresh,
                data={
                    "refresh": str(refresh_token),
                },
            )
            assert response.status_code == status.HTTP_200_OK

            device.refresh_from_db()
            assert device.last_login == last_login

    def test_device_is_set_to_logged_in_on_login_if_not_logged(
        self, app_user, user_password, client
    ):
        device = Device.objects.create(
            user=app_user,
            device_id="unique_id_for_device",
            registration_id="fcm_token",
            active_session=False,
        )
        assert not device.active
        response = client.post(
            self.endpoint,
            data={
                "username": app_user.username,
                "password": user_password,
                "device_id": "unique_id_for_device",
            },
        )
        assert response.status_code == status.HTTP_200_OK

        device.refresh_from_db()
        assert device.active_session
        assert device.active

    def test_device_is_set_to_not_logged_in_if_login_with_duplicated_device_id(
        self, app_user, user_password, client
    ):
        dummy_user = TigaUserFactory()
        device = Device.objects.create(
            user=dummy_user,
            device_id="unique_id_for_device",
            registration_id="fcm_token",
            active_session=True,
        )
        assert device.active
        # Login with same device_id but different user.
        response = client.post(
            self.endpoint,
            data={
                "username": app_user.username,
                "password": user_password,
                "device_id": "unique_id_for_device",
            },
        )
        assert response.status_code == status.HTTP_200_OK

        device.refresh_from_db()
        assert not device.active_session
        assert not device.active

    @pytest.mark.parametrize(
        "token_field",
        [
            "access_token",
            None,  # this is for refresh token
        ],
    )
    def test_token_verify_return_401_after_expiration(
        self, any_user, client, token_field
    ):
        with time_machine.travel("2024-01-01 00:00:00", tick=False) as traveller:
            token_class = import_string(
                api_settings.TOKEN_OBTAIN_SERIALIZER
            ).token_class
            token = token_class.for_user(any_user)

            # Access token
            response = client.post(
                self.endpoint_verify,
                data={
                    "token": str(getattr(token, token_field) if token_field else token),
                },
            )
            assert response.status_code == status.HTTP_200_OK

            traveller.shift(token.access_token.lifetime + timedelta(seconds=1))

            # Access token
            response = client.post(
                self.endpoint_verify,
                data={
                    "token": str(token.access_token),
                },
            )
            assert response.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
class TestMyUserAPI:
    endpoint = "/api/v1/me/"

    def test_me_includes_notification_topics(self, app_api_client, app_user):
        app_user.notification_topics.add("tag2", "tag1")

        response = app_api_client.get(self.endpoint)

        assert response.status_code == status.HTTP_200_OK
        assert sorted(response.data["notification_topics"]) == sorted(["tag1", "tag2"])


@pytest.mark.django_db
class TestUsersAPI:
    @pytest.fixture
    def endpoint(self, app_user):
        return f"/api/v1/users/{app_user.pk}/"

    def test_me_updates_notification_topics(self, app_api_client, app_user, endpoint):
        app_user.notification_topics.add("old-topic")
        response = app_api_client.patch(
            endpoint,
            data={"notification_topics": ["tag2", "tag1"]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert sorted(response.data["notification_topics"]) == sorted(["tag1", "tag2"])

        app_user.refresh_from_db()
        assert set(app_user.notification_topics.values_list("name", flat=True)) == {
            "tag1",
            "tag2",
        }

    def test_me_clears_notification_topics(self, app_api_client, app_user, endpoint):
        app_user.notification_topics.add("tag2", "tag1")

        response = app_api_client.patch(
            endpoint,
            data={"notification_topics": []},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["notification_topics"] == []

        app_user.refresh_from_db()
        assert app_user.notification_topics.count() == 0


@pytest.mark.django_db
class TestDeviceAPI:
    endpoint = "/api/v1/devices/"

    def test_device_is_set_to_inactive_if_new_duplicated_device_is_created(
        self, app_api_client
    ):
        dummy_user = TigaUserFactory()
        device = Device.objects.create(
            device_id="unique_id",
            registration_id="fcm_unique_token",
            user=dummy_user,
            type="android",
            model="test_model",
            os_name="android",
            os_version="32",
            active=True,
        )

        response = app_api_client.post(
            self.endpoint,
            data={
                "device_id": "another_unique_id",
                "fcm_token": device.registration_id,
                "type": "ios",
                "manufacturer": "another_manufacturer",
                "model": "another_model",
                "os": {"name": "iOs", "version": "another_version"},
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        device.refresh_from_db()
        assert not device.active

    def test_inactive_device_is_set_to_active_on_registration_id_change(
        self, app_user, app_api_client
    ):
        device = Device.objects.create(
            device_id="unique_id",
            registration_id="fcm_unique_token",
            user=app_user,
            type="android",
            model="test_model",
            os_name="android",
            os_version="32",
            active=False,
            active_session=True,
        )
        response = app_api_client.patch(
            self.endpoint + f"{device.device_id}/",
            data={
                "fcm_token": "fcm_unique_token2",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        device.refresh_from_db()
        assert device.active

    def test_device_without_device_id_is_updated_on_create(self, app_user):
        # The legacy API create devices from Report model, which does not set the device_id
        report = BiteReportFactory(
            user=app_user,
            device_manufacturer="test_make",
            device_model="test_model",
            os="iOs",
            os_version="testv123",
            os_language="es",
        )

        device = report.device
        assert device
        assert device.device_id is None
        assert device.registration_id is None

        # Need to set a deviec_token for the force_login
        # But not saving.
        device_pk = device.pk
        device.device_id = "unique_id"
        app_api_client = AppAPIClient(device=device)
        app_api_client.force_login(user=app_user)

        device.refresh_from_db()
        assert device.device_id is None

        response = app_api_client.post(
            self.endpoint,
            data={
                "device_id": "unique_id",
                "fcm_token": "fcm_token",
                "type": device.type,
                "manufacturer": device.manufacturer,
                "model": device.model,
                "os": {"name": device.os_name, "version": device.os_version},
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        device.refresh_from_db()
        assert device.device_id == "unique_id"
        assert device.pk == device_pk
        assert Device.objects.filter(user=app_user).count() == 1

    def test_device_with_same_fcm_token_is_updated_on_create(
        self, app_user, app_api_client
    ):
        device = Device.objects.create(
            user=app_user,
            device_id=None,
            registration_id="fcm_unique_token",
            type=DeviceType.ANDROID,
            model=None,
        )
        response = app_api_client.post(
            self.endpoint,
            data={
                "device_id": "unique_id",
                "fcm_token": "fcm_unique_token",
                "type": device.type,
                "manufacturer": device.manufacturer,
                "model": "new_model",
                "os": {"name": "test_os_name", "version": "test_os_version"},
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert Device.objects.filter(user=app_user).count() == 1
        device.refresh_from_db()
        assert device.device_id == "unique_id"
        assert device.model == "new_model"
        assert device.registration_id == "fcm_unique_token"
        assert device.os_name == "test_os_name"
        assert device.os_version == "test_os_version"

    def test_create_device_using_existing_mobile_app(self, app_api_client, app_user):
        mobile_app = MobileApp.objects.create(
            package_name="com.test.app", package_version="1.0.0"
        )

        response = app_api_client.post(
            self.endpoint,
            data={
                "device_id": "unique_id",
                "fcm_token": "fcm_unique_token",
                "type": DeviceType.ANDROID,
                "manufacturer": "test_make",
                "model": "new_model",
                "os": {"name": "test_os_name", "version": "test_os_version"},
                "mobile_app": {
                    "package_name": mobile_app.package_name,
                    "package_version": mobile_app.package_version,
                },
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        device = Device.objects.get(user=app_user, device_id="unique_id")
        assert device.mobile_app == mobile_app

    def test_update_device_using_existing_mobile_app(self, app_api_client, app_user):
        mobile_app = MobileApp.objects.create(
            package_name="com.test.app", package_version="1.0.0"
        )
        device = Device.objects.create(
            user=app_user,
            device_id="unique_id",
            registration_id="fcm_unique_token",
            type=DeviceType.ANDROID,
            model="test_model",
        )

        response = app_api_client.patch(
            self.endpoint + f"{device.device_id}/",
            data={
                "mobile_app": {
                    "package_name": mobile_app.package_name,
                    "package_version": mobile_app.package_version,
                }
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        device.refresh_from_db()
        assert device.mobile_app == mobile_app

    def test_returns_single_device_and_removes_conflicting_duplicates(
        self, app_api_client, app_user
    ):
        first_device_created_from_report = Device.objects.create(
            user=app_user,
            device_id=None,
            registration_id=None,
            active_session=True,
            last_login=timezone.now(),
            type=DeviceType.ANDROID,
            model="test_model",
        )
        assert not first_device_created_from_report.active

        first_report = BiteReportFactory(user=app_user, device_model="test_model")
        assert first_report.device == first_device_created_from_report

        second_device_created_from_token_api_v0 = Device.objects.create(
            user=app_user,
            device_id=None,
            registration_id="fcm_token",
            active_session=True,
            last_login=timezone.now(),
        )
        second_report = BiteReportFactory(user=app_user)
        assert second_report.device == second_device_created_from_token_api_v0

        response = app_api_client.post(
            self.endpoint,
            data={
                "device_id": "unique_id",
                "fcm_token": "fcm_token",
                "type": DeviceType.ANDROID,
                "manufacturer": "test_make",
                "model": "test_model",
                "os": {"name": "test_os_name", "version": "test_os_version"},
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        first_device_created_from_report.refresh_from_db()
        assert first_device_created_from_report.device_id == "unique_id"
        assert first_device_created_from_report.registration_id == "fcm_token"
        assert first_device_created_from_report.active

        with pytest.raises(Device.DoesNotExist):
            second_device_created_from_token_api_v0.refresh_from_db()

        first_report.refresh_from_db()
        assert first_report.device == first_device_created_from_report

        second_report.refresh_from_db()
        assert second_report.device == first_device_created_from_report


@pytest.mark.django_db
@pytest.mark.usefixtures("taxa")
class TestIdentificationTaskAnnotationsApi:
    @staticmethod
    def build_url(identification_task: IdentificationTask):
        return f"/api/v1/identification-tasks/{identification_task.pk}/annotations/"

    @pytest.fixture
    def endpoint(self, identification_task):
        return self.build_url(identification_task)

    @pytest.fixture
    def api_client(self, user):
        api_client = APIClient()
        api_client.force_login(user=user)

        return api_client

    @pytest.fixture
    def with_add_permission(self, user):
        return grant_permission_to_user(
            type="add", model_class=ExpertReportAnnotation, user=user
        )

    @pytest.fixture
    def common_post_data(self, taxon_root):
        return {
            "classification": {
                "taxon_id": taxon_root.pk,
                "confidence_label": "definitely",
            }
        }

    @pytest.mark.parametrize(
        "confidence_label, confidence",
        [
            ("definitely", 1),
            ("probably", 0.75),
        ],
    )
    def test_confidence_label_sets_obj_confidence(
        self,
        api_client,
        endpoint,
        common_post_data,
        with_add_permission,
        confidence_label,
        confidence,
    ):
        post_data = common_post_data
        post_data["classification"]["confidence_label"] = confidence_label

        response = api_client.post(endpoint, data=post_data, format="json")
        assert response.status_code == status.HTTP_201_CREATED

        annotation = ExpertReportAnnotation.objects.get(pk=response.data["id"])
        assert annotation.confidence == confidence

    @pytest.mark.parametrize(
        "is_executive, expected_decision_level",
        [
            (True, ExpertReportAnnotation.DecisionLevel.EXECUTIVE),
            (False, ExpertReportAnnotation.DecisionLevel.NORMAL),
        ],
    )
    def test_is_executive_sets_decision_level_executive(
        self,
        api_client,
        endpoint,
        user_with_role_supervisor_in_country,
        common_post_data,
        with_add_permission,
        is_executive,
        expected_decision_level,
    ):
        post_data = common_post_data
        post_data["is_executive"] = is_executive

        response = api_client.post(endpoint, data=post_data, format="json")
        assert response.status_code == status.HTTP_201_CREATED

        annotation = ExpertReportAnnotation.objects.get(pk=response.data["id"])
        assert annotation.decision_level == expected_decision_level

    @pytest.mark.parametrize(
        "status, expected_result",
        [
            (ExpertReportAnnotation.Status.FLAGGED, True),
            (ExpertReportAnnotation.Status.HIDDEN, False),
            (ExpertReportAnnotation.Status.PUBLIC, False),
        ],
    )
    def test_is_flagged_representation(
        self, identification_task, user, api_client, endpoint, status, expected_result
    ):
        obj = ExpertReportAnnotationFactory(
            identification_task=identification_task, user=user, status=status
        )

        response = api_client.get(endpoint + f"{obj.pk}/", format="json")
        assert response.status_code == 200
        assert response.data["is_flagged"] == expected_result

    @pytest.mark.parametrize(
        "is_flagged, expected_result",
        [
            (True, ExpertReportAnnotation.Status.FLAGGED),
            (False, ExpertReportAnnotation.Status.PUBLIC),
        ],
    )
    def test_is_flagged_sets_status_to_flagged(
        self,
        api_client,
        endpoint,
        common_post_data,
        with_add_permission,
        is_flagged,
        expected_result,
    ):
        post_data = common_post_data
        post_data["is_flagged"] = is_flagged

        response = api_client.post(endpoint, data=post_data, format="json")
        assert response.status_code == status.HTTP_201_CREATED

        annotation = ExpertReportAnnotation.objects.get(pk=response.data["id"])
        assert annotation.status == expected_result

    def test_empty_observation_flags(
        self, api_client, endpoint, common_post_data, with_add_permission
    ):
        post_data = common_post_data
        # Ensure observation_flags is not set
        post_data.pop("observation_flags", None)

        response = api_client.post(endpoint, data=post_data, format="json")
        assert response.status_code == status.HTTP_201_CREATED

        assert not response.data["observation_flags"]["is_favourite"]
        assert response.data["observation_flags"]["is_visible"]

    @pytest.mark.parametrize(
        "is_visible, expected_result",
        [
            (True, ExpertReportAnnotation.Status.PUBLIC),
            (False, ExpertReportAnnotation.Status.HIDDEN),
        ],
    )
    def test_is_visible_sets_status_to_public(
        self,
        api_client,
        endpoint,
        common_post_data,
        with_add_permission,
        is_visible,
        expected_result,
    ):
        post_data = common_post_data
        post_data["observation_flags"] = {"is_visible": is_visible}

        response = api_client.post(endpoint, data=post_data, format="json")
        assert response.status_code == status.HTTP_201_CREATED

        annotation = ExpertReportAnnotation.objects.get(pk=response.data["id"])
        assert annotation.status == expected_result

    @pytest.mark.parametrize("is_favourite", [True, False])
    def test_is_favourite(
        self, api_client, endpoint, common_post_data, with_add_permission, is_favourite
    ):
        post_data = common_post_data
        post_data["observation_flags"] = {"is_favourite": is_favourite}

        response = api_client.post(endpoint, data=post_data, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["observation_flags"]["is_favourite"] == is_favourite

        annotation = ExpertReportAnnotation.objects.get(pk=response.data["id"])
        assert annotation.is_favourite == is_favourite

    @pytest.mark.parametrize(
        "taxon, sex, is_blood_fed, is_gravid, expected_status_code",
        [
            (None, "male", False, False, status.HTTP_400_BAD_REQUEST),
            (None, "female", False, False, status.HTTP_400_BAD_REQUEST),
            (
                pytest.lazy_fixture("taxon_root"),
                "male",
                False,
                False,
                status.HTTP_201_CREATED,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                "male",
                False,
                True,
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                "male",
                True,
                False,
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                "male",
                True,
                True,
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                "female",
                False,
                False,
                status.HTTP_201_CREATED,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                "female",
                False,
                True,
                status.HTTP_201_CREATED,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                "female",
                True,
                False,
                status.HTTP_201_CREATED,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                "female",
                True,
                True,
                status.HTTP_201_CREATED,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                None,
                None,
                None,
                status.HTTP_201_CREATED,
            ),
        ],
    )
    def test_characteristics(
        self,
        api_client,
        user,
        endpoint,
        identification_task,
        common_post_data,
        with_add_permission,
        taxon,
        sex,
        is_blood_fed,
        is_gravid,
        expected_status_code,
    ):
        post_data = common_post_data
        post_data["best_photo_uuid"] = identification_task.photo.uuid
        if taxon:
            post_data["classification"] = {
                "taxon_id": taxon.pk,
                "confidence_label": "definitely",
            }
        else:
            post_data.pop("classification", None)

        post_data["characteristics"] = (
            {"sex": sex, "is_blood_fed": is_blood_fed, "is_gravid": is_gravid}
            if sex
            else None
        )

        response = api_client.post(endpoint, data=post_data, format="json")
        assert response.status_code == expected_status_code
        if expected_status_code == status.HTTP_201_CREATED:
            annotation = ExpertReportAnnotation.objects.get(
                identification_task=identification_task, user=user
            )
            assert annotation.sex == sex
            assert annotation.is_blood_fed == is_blood_fed
            assert annotation.is_gravid == is_gravid

    @pytest.mark.parametrize("pre_assign", [True, False])
    def test_POST_always_saves_validation_complete_True(
        self,
        pre_assign,
        api_client,
        endpoint,
        identification_task,
        user,
        common_post_data,
        with_add_permission,
    ):
        if pre_assign:
            identification_task.assign_to_user(user=user)
            annotation = ExpertReportAnnotation.objects.get(
                user=user, identification_task=identification_task
            )

        response = api_client.post(endpoint, data=common_post_data, format="json")
        assert response.status_code == status.HTTP_201_CREATED

        if pre_assign:
            annotation.refresh_from_db()
        else:
            annotation = ExpertReportAnnotation.objects.get(pk=response.data["id"])
        assert annotation.is_finished

    def test_classification_null_shoud_set_status_to_hidden(
        self, api_client, endpoint, common_post_data, with_add_permission
    ):
        post_data = common_post_data
        post_data["classification"] = None
        # NOTE: force is_visible. Should set to hidden anyways.
        post_data["observation_flags"] = {"is_visible": True}

        response = api_client.post(endpoint, data=post_data, format="json")
        assert response.status_code == status.HTTP_201_CREATED

        annotation = ExpertReportAnnotation.objects.get(pk=response.data["id"])
        assert annotation.status == ExpertReportAnnotation.Status.HIDDEN
        assert annotation.taxon is None

    @pytest.mark.parametrize("in_workspace_collaboration", [True, False])
    def test_annotate_to_workspace_without_perms_should_return_403(
        self, api_client, user, common_post_data, in_workspace_collaboration
    ):
        workspace = WorkspaceFactory()
        WorkspaceMembership.objects.create(
            workspace=workspace, user=user, role=WorkspaceMembership.Role.ANNOTATOR
        )
        another_workspace = WorkspaceFactory()
        if in_workspace_collaboration:
            WorkspaceCollaborationGroupFactory(
                workspaces=[workspace, another_workspace],
            )

        identification_task = IdentificationTaskFactory(
            report__point=another_workspace.country.geom.point_on_surface
        )

        endpoint = self.build_url(identification_task)
        response = api_client.post(endpoint, data=common_post_data, format="json")
        assert response.status_code == (
            status.HTTP_201_CREATED
            if in_workspace_collaboration
            else status.HTTP_403_FORBIDDEN
        )

    @pytest.mark.parametrize(
        "role, expected_status_code",
        [
            (WorkspaceMembership.Role.SUPERVISOR, status.HTTP_201_CREATED),
            (WorkspaceMembership.Role.ANNOTATOR, status.HTTP_403_FORBIDDEN),
            (WorkspaceMembership.Role.MEMBER, status.HTTP_403_FORBIDDEN),
        ],
    )
    def test_annotate_on_closed_tasks_by_photo_prediction(
        self,
        api_client,
        user,
        common_post_data,
        role: WorkspaceMembership.Role,
        expected_status_code,
    ):
        workspace = WorkspaceFactory()
        identification_task = IdentificationTaskFactory(
            report__point=workspace.country.geom.point_on_surface
        )
        WorkspaceMembership.objects.create(
            user=user,
            workspace=workspace,
            role=role,
        )

        photo = identification_task.photo
        _ = create_photo_prediction(photo=photo, is_decisive=True)

        response = api_client.post(
            self.build_url(identification_task), data=common_post_data, format="json"
        )
        assert response.status_code == expected_status_code


@pytest.mark.django_db
@pytest.mark.usefixtures("taxa")
class TestIdentificationTaskReviewApi:
    @pytest.fixture
    def endpoint(self, identification_task):
        return f"/api/v1/identification-tasks/{identification_task.report.pk}/review/"

    @pytest.fixture
    def api_client(self, user_with_role_reviewer_in_country):
        api_client = APIClient()
        api_client.force_login(user=user_with_role_reviewer_in_country)

        return api_client

    @time_machine.travel("2024-01-01 00:00:00", tick=False)
    def test_agree_review(
        self,
        api_client,
        endpoint,
        user_with_role_reviewer_in_country,
        identification_task,
    ):
        assert (
            ExpertReportAnnotation.objects.filter(
                identification_task=identification_task,
                user=user_with_role_reviewer_in_country,
            ).count()
            == 0
        )

        # NOTE: this is needed due to the way the review process is structured
        identification_task.is_safe = True
        identification_task.save()

        response = api_client.post(endpoint, data={"action": "agree"}, format="json")
        assert response.status_code == status.HTTP_201_CREATED

        # Not expert report annotation created
        assert (
            ExpertReportAnnotation.objects.filter(
                identification_task=identification_task,
                user=user_with_role_reviewer_in_country,
            ).count()
            == 0
        )

        identification_task.refresh_from_db()
        assert identification_task.review_type == IdentificationTask.Review.AGREE
        assert identification_task.reviewed_at == timezone.now()
        assert identification_task.reviewed_by == user_with_role_reviewer_in_country

    @time_machine.travel("2024-01-01 00:00:00", tick=False)
    def test_overwrite_review_create_expertreportannotation(
        self,
        api_client,
        endpoint,
        user_with_role_reviewer_in_country,
        identification_task,
        taxon_root,
    ):
        assert (
            ExpertReportAnnotation.objects.filter(
                identification_task=identification_task,
                user=user_with_role_reviewer_in_country,
            ).count()
            == 0
        )

        another_photo = PhotoFactory(report=identification_task.report)

        response = api_client.post(
            endpoint,
            data={
                "action": "overwrite",
                "public_photo_uuid": another_photo.uuid,
                "is_safe": True,
                "public_note": "new test public note",
                "classification": {
                    "taxon_id": taxon_root.pk,
                    "confidence_label": "definitely",
                },
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED

        annotation = ExpertReportAnnotation.objects.get(
            identification_task=identification_task,
            user=user_with_role_reviewer_in_country,
        )
        assert annotation.decision_level == ExpertReportAnnotation.DecisionLevel.FINAL
        assert annotation.status == ExpertReportAnnotation.Status.PUBLIC
        assert annotation.is_finished
        assert annotation.best_photo.uuid == another_photo.uuid
        assert not annotation.is_simplified

        identification_task.refresh_from_db()
        assert identification_task.review_type == IdentificationTask.Review.OVERWRITE
        assert identification_task.reviewed_at == timezone.now()
        assert identification_task.reviewed_by == user_with_role_reviewer_in_country
        assert identification_task.is_safe
        assert identification_task.public_note == "new test public note"
        assert identification_task.taxon == taxon_root
        assert identification_task.confidence == 1
        assert identification_task.photo == another_photo

    @pytest.mark.parametrize(
        "taxon, sex, is_blood_fed, is_gravid, expected_status_code",
        [
            (None, "male", False, False, status.HTTP_400_BAD_REQUEST),
            (None, "female", False, False, status.HTTP_400_BAD_REQUEST),
            (
                pytest.lazy_fixture("taxon_root"),
                "male",
                False,
                False,
                status.HTTP_201_CREATED,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                "male",
                False,
                True,
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                "male",
                True,
                False,
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                "male",
                True,
                True,
                status.HTTP_400_BAD_REQUEST,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                "female",
                False,
                False,
                status.HTTP_201_CREATED,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                "female",
                False,
                True,
                status.HTTP_201_CREATED,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                "female",
                True,
                False,
                status.HTTP_201_CREATED,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                "female",
                True,
                True,
                status.HTTP_201_CREATED,
            ),
            (
                pytest.lazy_fixture("taxon_root"),
                None,
                None,
                None,
                status.HTTP_201_CREATED,
            ),
        ],
    )
    def test_characteristics(
        self,
        api_client,
        endpoint,
        user_with_role_reviewer_in_country,
        identification_task,
        taxon,
        sex,
        is_blood_fed,
        is_gravid,
        expected_status_code,
    ):
        assert (
            ExpertReportAnnotation.objects.filter(
                identification_task=identification_task,
                user=user_with_role_reviewer_in_country,
            ).count()
            == 0
        )

        another_photo = PhotoFactory(report=identification_task.report)

        post_data = {
            "action": "overwrite",
            "public_photo_uuid": another_photo.uuid,
            "is_safe": True,
            "public_note": "new test public note",
        }
        if taxon:
            post_data["classification"] = {
                "taxon_id": taxon.pk,
                "confidence_label": "definitely",
            }

        post_data["characteristics"] = (
            {"sex": sex, "is_blood_fed": is_blood_fed, "is_gravid": is_gravid}
            if sex
            else None
        )

        response = api_client.post(endpoint, data=post_data, format="json")
        assert response.status_code == expected_status_code
        if expected_status_code == status.HTTP_201_CREATED:
            annotation = ExpertReportAnnotation.objects.get(
                identification_task=identification_task,
                user=user_with_role_reviewer_in_country,
            )
            assert annotation.sex == sex
            assert annotation.is_blood_fed == is_blood_fed
            assert annotation.is_gravid == is_gravid

            identification_task.refresh_from_db()
            assert identification_task.sex == sex
            assert identification_task.is_blood_fed == is_blood_fed
            assert identification_task.is_gravid == is_gravid

    def test_overwrite_and_existing_review_with_characteristics_None(
        self,
        api_client,
        endpoint,
        user_with_role_reviewer_in_country,
        identification_task,
        taxon_root,
    ):
        # Create a review with characteristics
        review = ExpertReportAnnotationFactory(
            # decision_level FINAL means review.
            decision_level=ExpertReportAnnotation.DecisionLevel.FINAL,
            identification_task=identification_task,
            user=user_with_role_reviewer_in_country,
            taxon=taxon_root,
            confidence=1.0,
            sex="female",
            is_blood_fed=True,
            is_gravid=True,
        )
        another_photo = PhotoFactory(report=identification_task.report)

        post_data = {
            "action": "overwrite",
            "public_photo_uuid": another_photo.uuid,
            "is_safe": True,
            "public_note": "Test",
            "classification": {
                "taxon_id": taxon_root.pk,
                "confidence_label": "definitely",
            },
            "characteristics": None,  # This is what is being tested.
        }
        response = api_client.post(endpoint, data=post_data, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        review.refresh_from_db()
        assert review.sex is None
        assert review.is_blood_fed is None
        assert review.is_gravid is None

        identification_task.refresh_from_db()
        assert identification_task.sex is None
        assert identification_task.is_blood_fed is None
        assert identification_task.is_gravid is None


@pytest.mark.django_db
class TestPermissionsApi:
    @pytest.fixture
    def me_endpoint(self):
        return "/api/v1/me/permissions/"

    @pytest.fixture
    def api_client(self, user):
        api_client = APIClient()
        api_client.force_login(user=user)

        return api_client

    def test_unauthenticated_user_gets_401(self):
        client = APIClient()
        response = client.get("/api/v1/me/permissions/", format="json")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_response_structure_for_user_without_permissions(
        self, api_client, me_endpoint
    ):
        """Test that the response has the correct structure with all permission groups."""
        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK

        # Check all top-level keys are present
        assert "annotation" in response.data
        assert "identification_task" in response.data
        assert "review" in response.data
        assert "message" in response.data

        # Check each permission group has CRUD keys
        for permission_group in [
            "annotation",
            "identification_task",
            "review",
            "message",
        ]:
            assert "add" in response.data[permission_group]
            assert "change" in response.data[permission_group]
            assert "view" in response.data[permission_group]
            assert "delete" in response.data[permission_group]

        # All should be False for a user without permissions
        assert not response.data["annotation"]["add"]
        assert not response.data["annotation"]["change"]
        assert not response.data["annotation"]["view"]
        assert not response.data["annotation"]["delete"]

        assert not response.data["identification_task"]["add"]
        assert not response.data["identification_task"]["change"]
        assert not response.data["identification_task"]["view"]
        assert not response.data["identification_task"]["delete"]

        assert not response.data["review"]["add"]
        assert not response.data["review"]["change"]
        assert not response.data["review"]["view"]
        assert not response.data["review"]["delete"]

        assert not response.data["message"]["add"]
        assert not response.data["message"]["change"]
        assert not response.data["message"]["view"]
        assert not response.data["message"]["delete"]

    # Annotation Permission Tests
    def test_annotation_add_permission(self, api_client, user, me_endpoint):
        grant_permission_to_user(
            type="add", model_class=ExpertReportAnnotation, user=user
        )

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["annotation"]["add"]
        assert not response.data["annotation"]["change"]
        assert not response.data["annotation"]["view"]
        assert not response.data["annotation"]["delete"]

    def test_annotation_change_permission(self, api_client, user, me_endpoint):
        grant_permission_to_user(
            type="change", model_class=ExpertReportAnnotation, user=user
        )

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert not response.data["annotation"]["add"]
        assert response.data["annotation"]["change"]
        assert not response.data["annotation"]["view"]
        assert not response.data["annotation"]["delete"]

    def test_annotation_view_permission(self, api_client, user, me_endpoint):
        grant_permission_to_user(
            type="view", model_class=ExpertReportAnnotation, user=user
        )

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert not response.data["annotation"]["add"]
        assert not response.data["annotation"]["change"]
        assert response.data["annotation"]["view"]
        assert not response.data["annotation"]["delete"]

    def test_annotation_delete_permission(self, api_client, user, me_endpoint):
        grant_permission_to_user(
            type="delete", model_class=ExpertReportAnnotation, user=user
        )

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert not response.data["annotation"]["add"]
        assert not response.data["annotation"]["change"]
        assert not response.data["annotation"]["view"]
        assert response.data["annotation"]["delete"]

    def test_annotation_all_permissions(self, api_client, user, me_endpoint):
        for permission_type in ["add", "change", "view", "delete"]:
            grant_permission_to_user(
                type=permission_type, model_class=ExpertReportAnnotation, user=user
            )

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["annotation"]["add"]
        assert response.data["annotation"]["change"]
        assert response.data["annotation"]["view"]
        assert response.data["annotation"]["delete"]

    # Identification Task Permission Tests
    def test_identification_task_add_permission(self, api_client, user, me_endpoint):
        grant_permission_to_user(type="add", model_class=IdentificationTask, user=user)

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["identification_task"]["add"]
        assert not response.data["identification_task"]["change"]
        assert not response.data["identification_task"]["view"]
        assert not response.data["identification_task"]["delete"]

    def test_identification_task_change_permission(self, api_client, user, me_endpoint):
        grant_permission_to_user(
            type="change", model_class=IdentificationTask, user=user
        )

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert not response.data["identification_task"]["add"]
        assert response.data["identification_task"]["change"]
        assert not response.data["identification_task"]["view"]
        assert not response.data["identification_task"]["delete"]

    def test_identification_task_view_permission(self, api_client, user, me_endpoint):
        grant_permission_to_user(type="view", model_class=IdentificationTask, user=user)

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert not response.data["identification_task"]["add"]
        assert not response.data["identification_task"]["change"]
        assert response.data["identification_task"]["view"]
        assert not response.data["identification_task"]["delete"]

    def test_identification_task_delete_permission(self, api_client, user, me_endpoint):
        grant_permission_to_user(
            type="delete", model_class=IdentificationTask, user=user
        )

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert not response.data["identification_task"]["add"]
        assert not response.data["identification_task"]["change"]
        assert not response.data["identification_task"]["view"]
        assert response.data["identification_task"]["delete"]

    def test_identification_task_all_permissions(self, api_client, user, me_endpoint):
        for permission_type in ["add", "change", "view", "delete"]:
            grant_permission_to_user(
                type=permission_type, model_class=IdentificationTask, user=user
            )

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["identification_task"]["add"]
        assert response.data["identification_task"]["change"]
        assert response.data["identification_task"]["view"]
        assert response.data["identification_task"]["delete"]

    # Review Permission Tests (special handling)
    def test_review_add_permission_grants_add_change_view(
        self, api_client, user, me_endpoint
    ):
        """Review permissions are special: add_review grants add, change, and view."""
        grant_permission_to_user(
            codename="add_review", model_class=IdentificationTask, user=user
        )

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["review"]["add"]
        assert response.data["review"]["change"]
        assert response.data["review"]["view"]
        assert not response.data["review"]["delete"]

    def test_review_permissions_without_add_review(self, api_client, user, me_endpoint):
        """Without add_review permission, all review permissions should be False."""
        # Grant some other permission to ensure we're testing review specifically
        grant_permission_to_user(
            type="view", model_class=ExpertReportAnnotation, user=user
        )

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert not response.data["review"]["add"]
        assert not response.data["review"]["change"]
        assert not response.data["review"]["view"]
        assert not response.data["review"]["delete"]

    # Message Permission Tests
    def test_message_add_permission(self, api_client, user, me_endpoint):
        grant_permission_to_user(type="add", model_class=Notification, user=user)

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["message"]["add"]
        assert not response.data["message"]["change"]
        assert not response.data["message"]["view"]
        assert not response.data["message"]["delete"]

    def test_message_change_permission(self, api_client, user, me_endpoint):
        grant_permission_to_user(type="change", model_class=Notification, user=user)

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert not response.data["message"]["add"]
        assert response.data["message"]["change"]
        assert not response.data["message"]["view"]
        assert not response.data["message"]["delete"]

    def test_message_view_permission(self, api_client, user, me_endpoint):
        grant_permission_to_user(type="view", model_class=Notification, user=user)

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert not response.data["message"]["add"]
        assert not response.data["message"]["change"]
        assert response.data["message"]["view"]
        assert not response.data["message"]["delete"]

    def test_message_delete_permission(self, api_client, user, me_endpoint):
        grant_permission_to_user(type="delete", model_class=Notification, user=user)

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert not response.data["message"]["add"]
        assert not response.data["message"]["change"]
        assert not response.data["message"]["view"]
        assert response.data["message"]["delete"]

    def test_message_add_and_view_permissions(self, api_client, user, me_endpoint):
        """Test combination of add and view permissions for messages."""
        grant_permission_to_user(type="add", model_class=Notification, user=user)
        grant_permission_to_user(type="view", model_class=Notification, user=user)

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["message"]["add"]
        assert not response.data["message"]["change"]
        assert response.data["message"]["view"]
        assert not response.data["message"]["delete"]

    def test_message_all_permissions(self, api_client, user, me_endpoint):
        for permission_type in ["add", "change", "view", "delete"]:
            grant_permission_to_user(
                type=permission_type, model_class=Notification, user=user
            )

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["message"]["add"]
        assert response.data["message"]["change"]
        assert response.data["message"]["view"]
        assert response.data["message"]["delete"]

    # Superuser Tests
    def test_superuser_has_all_permissions(self, api_client, user, me_endpoint):
        user.is_superuser = True
        user.save()

        response = api_client.get(me_endpoint, format="json")
        assert response.status_code == status.HTTP_200_OK

        # Superuser should have all permissions
        for permission_group in [
            "annotation",
            "identification_task",
            "review",
            "message",
        ]:
            assert response.data[permission_group]["add"]
            assert response.data[permission_group]["change"]
            assert response.data[permission_group]["view"]
            # Review delete is always False, even for superuser
            if permission_group == "review":
                assert not response.data[permission_group]["delete"]
            else:
                assert response.data[permission_group]["delete"]


@pytest.mark.django_db
class TestFixesApi:
    @pytest.fixture
    def endpoint(self):
        return "/api/v1/fixes/"

    @pytest.mark.parametrize(
        "user_last_location, user_last_location_update, fix_creation_time, expected_user_last_location, expected_user_last_location_update",
        [
            (
                None,
                None,
                timezone.datetime(2024, 1, 1, tzinfo=timezone.utc),
                Point(0.1, 0.1, srid=4326),
                timezone.datetime(2024, 1, 1, tzinfo=timezone.utc),
            ),
            (
                Point(10.0, 20.0, srid=4326),
                timezone.datetime(2024, 1, 1, tzinfo=timezone.utc),
                timezone.datetime(2024, 1, 1, tzinfo=timezone.utc),
                Point(0.1, 0.1, srid=4326),
                timezone.datetime(2024, 1, 1, tzinfo=timezone.utc),
            ),
            (
                Point(10.0, 20.0, srid=4326),
                timezone.datetime(2024, 1, 2, tzinfo=timezone.utc),
                timezone.datetime(2024, 1, 1, tzinfo=timezone.utc),
                Point(10.0, 20.0, srid=4326),
                timezone.datetime(2024, 1, 2, tzinfo=timezone.utc),
            ),
            (
                Point(10.0, 20.0, srid=4326),
                timezone.datetime(2024, 1, 1, tzinfo=timezone.utc),
                timezone.datetime(2024, 1, 2, tzinfo=timezone.utc),
                Point(0.1, 0.1, srid=4326),
                timezone.datetime(2024, 1, 2, tzinfo=timezone.utc),
            ),
        ],
    )
    def test_user_last_location_is_updated_on_fix_creation(
        self,
        app_user: TigaUser,
        app_api_client,
        endpoint,
        user_last_location,
        user_last_location_update,
        fix_creation_time,
        expected_user_last_location,
        expected_user_last_location_update,
    ):
        app_user.last_location = user_last_location
        app_user.last_location_update = user_last_location_update
        app_user.save()
        response = app_api_client.post(
            endpoint,
            data={
                "coverage_uuid": str(uuid.uuid4()),
                "created_at": fix_creation_time,
                "sent_at": fix_creation_time,
                "point": {"longitude": 0.1, "latitude": 0.1},
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED

        app_user.refresh_from_db()
        assert app_user.last_location == expected_user_last_location
        assert app_user.last_location_update == expected_user_last_location_update


@pytest.mark.django_db
class TestMessagesApi:
    endpoint = "/api/v1/messages/"
    bypass_audience_scope_permission = "bypass_audience_scope"

    @pytest.fixture
    def api_client(self, user):
        api_client = APIClient()
        api_client.force_login(user=user)

        return api_client

    @pytest.fixture
    def permitted_user(self, user):
        grant_permission_to_user(type="add", model_class=Notification, user=user)
        return user

    @pytest.fixture
    def notifier_user(self, user):
        grant_permission_to_user(type="add", model_class=Notification, user=user)
        grant_permission_to_user(type="view", model_class=Notification, user=user)
        grant_permission_to_user(
            model_class=Notification,
            user=user,
            codename=self.bypass_audience_scope_permission,
        )
        return user

    @staticmethod
    def _grant_audience_geometry_scope_to_user(user, geometry):
        geometry_multipolygon = MultiPolygon(geometry, srid=geometry.srid)
        workspace = WorkspaceFactory(
            country=CountryFactory(geom=geometry_multipolygon),
            geom=geometry_multipolygon,
        )
        WorkspaceCollaborationGroupFactory(workspaces=[workspace], reviewers=[user])

    def test_create_message_to_users(self, app_user, api_client, permitted_user):
        response = api_client.post(
            self.endpoint,
            data={
                "target": "users",
                "user_uuids": [str(app_user.pk)],
                "content": {
                    "title": {
                        "en": "Test Notification",
                    },
                    "body": {
                        "en": "This is a test notification.",
                    },
                },
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        notification = Notification.objects.get(pk=response.data["id"])

        assert notification.expert == permitted_user
        notification_content = notification.notification_content
        assert notification_content.title_en == "Test Notification"
        assert notification_content.body_html_en == "This is a test notification."

        recipient = NotificationRecipient.objects.filter(
            notification=notification, user=app_user
        ).first()
        assert recipient is not None
        assert not recipient.is_read

    def test_create_message_to_audience(self, api_client, permitted_user, simple_poly):
        self._grant_audience_geometry_scope_to_user(
            user=permitted_user,
            geometry=simple_poly,
        )

        # Create a user within the area of the simple_poly to ensure they receive the notification
        tigauser = TigaUserFactory(last_location=simple_poly.point_on_surface)

        response = api_client.post(
            self.endpoint,
            data={
                "target": "audience",
                "audience": {"in_area": json.loads(simple_poly.geojson)},
                "content": {
                    "title": {
                        "en": "Test Notification",
                    },
                    "body": {
                        "en": "This is a test notification.",
                    },
                },
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        notification = Notification.objects.get(pk=response.data["id"])

        assert notification.expert == permitted_user
        notification_content = notification.notification_content
        assert notification_content.title_en == "Test Notification"
        assert notification_content.body_html_en == "This is a test notification."

        recipients_qs = NotificationRecipient.objects.filter(notification=notification)
        assert recipients_qs.count() == 1
        assert recipients_qs.filter(user=tigauser, is_read=False).exists()

    def test_create_message_to_audience_by_notification_topics(
        self, api_client, permitted_user
    ):
        matching_user = TigaUserFactory()
        matching_user.notification_topics.add("risk")

        non_matching_user = TigaUserFactory()
        non_matching_user.notification_topics.add("other")

        response = api_client.post(
            self.endpoint,
            data={
                "target": "audience",
                "audience": {"notification_topics": ["risk"]},
                "content": {
                    "title": {
                        "en": "Test Notification",
                    },
                    "body": {
                        "en": "This is a test notification.",
                    },
                },
            },
            format="json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        notification = Notification.objects.get(pk=response.data["id"])

        recipients_qs = NotificationRecipient.objects.filter(notification=notification)
        assert recipients_qs.count() == 1
        assert recipients_qs.filter(user=matching_user, is_read=False).exists()
        assert not recipients_qs.filter(user=non_matching_user).exists()

    def test_create_message_to_users_send_push(
        self, app_user, api_client, permitted_user
    ):
        with patch(
            "mosquito_alert.notifications.models.Notification.send_to_user"
        ) as mock_send:
            response = api_client.post(
                self.endpoint,
                data={
                    "target": "users",
                    "user_uuids": [str(app_user.pk)],
                    "content": {
                        "title": {
                            "en": "Test Notification",
                        },
                        "body": {
                            "en": "This is a test notification.",
                        },
                    },
                },
                format="json",
            )

            assert response.status_code == status.HTTP_201_CREATED

            mock_send.assert_called_once()

    def test_create_message_to_audience_send_push(
        self, api_client, permitted_user, simple_poly
    ):
        self._grant_audience_geometry_scope_to_user(
            user=permitted_user,
            geometry=simple_poly,
        )

        with patch(
            "mosquito_alert.notifications.models.Notification._send_to_audience"
        ) as mock_send:
            response = api_client.post(
                self.endpoint,
                data={
                    "target": "audience",
                    "audience": {"in_area": json.loads(simple_poly.geojson)},
                    "content": {
                        "title": {
                            "en": "Test Notification",
                        },
                        "body": {
                            "en": "This is a test notification.",
                        },
                    },
                },
                format="json",
            )

            assert response.status_code == status.HTTP_201_CREATED

            mock_send.assert_called_once_with()

    def test_create_message_to_audience_outside_collaboration_scope_is_rejected(
        self, api_client, permitted_user, simple_poly
    ):
        outside_poly = Polygon(
            (
                (-70.8, -33.6),
                (-70.3, -33.6),
                (-70.3, -33.2),
                (-70.8, -33.2),
                (-70.8, -33.6),
            ),
            srid=4326,
        )
        self._grant_audience_geometry_scope_to_user(
            user=permitted_user,
            geometry=outside_poly,
        )

        response = api_client.post(
            self.endpoint,
            data={
                "target": "audience",
                "audience": {"in_area": json.loads(simple_poly.geojson)},
                "content": {
                    "title": {
                        "en": "Test Notification",
                    },
                    "body": {
                        "en": "This is a test notification.",
                    },
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "errors" in response.data
        assert any(error.get("attr") == "audience" for error in response.data["errors"])

    def test_create_message_to_audience_outside_collaboration_scope_is_allowed_with_bypass_permission(
        self, api_client, notifier_user, simple_poly
    ):
        tigauser = TigaUserFactory(last_location=simple_poly.point_on_surface)

        response = api_client.post(
            self.endpoint,
            data={
                "target": "audience",
                "audience": {"in_area": json.loads(simple_poly.geojson)},
                "content": {
                    "title": {
                        "en": "Test Notification",
                    },
                    "body": {
                        "en": "This is a test notification.",
                    },
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        notification = Notification.objects.get(pk=response.data["id"])
        assert notification.expert == notifier_user

        recipients_qs = NotificationRecipient.objects.filter(notification=notification)
        assert recipients_qs.count() == 1
        assert recipients_qs.filter(user=tigauser, is_read=False).exists()
