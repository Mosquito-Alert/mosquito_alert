from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from mosquito_alert.fixes.models import Fix

GRID_SIZE = Fix.GRID_SIZE


class FixMaskCoordinateTests(SimpleTestCase):
    def test_grid_values_are_unchanged_longitude(self):
        for k in range(-7200, 7201):
            expected = round(k * GRID_SIZE, 5)
            self.assertEqual(Fix.mask_coordinate(k * GRID_SIZE), expected)
            self.assertEqual(Fix.mask_coordinate(float(f'{expected:.5f}')), expected)

    def test_grid_values_are_unchanged_latitude(self):
        for k in range(-3600, 3601):
            expected = round(k * GRID_SIZE, 5)
            self.assertEqual(Fix.mask_coordinate(k * GRID_SIZE), expected)
            self.assertEqual(Fix.mask_coordinate(float(f'{expected:.5f}')), expected)

    def test_negative_coordinates_round_down_to_cell_corner(self):
        cases = {-0.075: -0.075, -0.3: -0.3, -0.751: -0.775, -0.025: -0.025, -179.99: -180.0}
        for value, expected in cases.items():
            self.assertEqual(Fix.mask_coordinate(value), expected)

    def test_raw_positions_round_down_to_cell_corner(self):
        cases = {2.1612: 2.15, 2.15: 2.15, 2.125: 2.125, 41.67419: 41.65, 2.79036: 2.775, 0.024: 0.0}
        for value, expected in cases.items():
            self.assertEqual(Fix.mask_coordinate(value), expected)

    def test_masking_twice_equals_masking_once(self):
        for value in (2.15, 2.1612, -0.075, -0.751, 41.67419, 0.0):
            once = Fix.mask_coordinate(value)
            self.assertEqual(Fix.mask_coordinate(once), once)

    def test_issue_514_table(self):
        cases = {86 * GRID_SIZE: 2.15, 81 * GRID_SIZE: 2.025, 43 * GRID_SIZE: 1.075}
        for value, expected in cases.items():
            self.assertEqual(Fix.mask_coordinate(value), expected)


class FixSaveTests(TestCase):
    def _make_fix(self, lon, lat):
        return Fix.objects.create(
            masked_lon=lon,
            masked_lat=lat,
            fix_time=timezone.now(),
            phone_upload_time=timezone.now(),
        )

    def test_save_keeps_an_already_masked_fix(self):
        fix = self._make_fix(2.15, 41.65)
        fix.refresh_from_db()
        self.assertEqual(fix.masked_lon, 2.15)
        self.assertEqual(fix.masked_lat, 41.65)

    def test_saving_the_same_fix_twice_leaves_it_unchanged(self):
        fix = self._make_fix(2.15, 41.65)
        fix.save()
        fix.save()
        fix.refresh_from_db()
        self.assertEqual(fix.masked_lon, 2.15)
        self.assertEqual(fix.masked_lat, 41.65)

    def test_raw_fix_is_still_masked_on_save(self):
        fix = self._make_fix(2.1612, 41.67419)
        fix.refresh_from_db()
        self.assertEqual(fix.masked_lon, 2.15)
        self.assertEqual(fix.masked_lat, 41.65)
