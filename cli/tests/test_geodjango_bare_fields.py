"""GeoDjango field classes imported by name are fields, not missing columns.

``from django.contrib.gis.db.models import PointField`` followed by
``location = PointField()`` used to drop the column, so ``drift`` reported
it as an extra column in the database.
"""

from __future__ import annotations

import unittest

from orm_lens.parser import parse_models_file


class GeoDjangoBareFieldsTest(unittest.TestCase):
    def test_geometry_fields_imported_by_name_are_fields(self) -> None:
        src = (
            "from django.contrib.gis.db.models import (\n"
            "    GeometryField, PointField, LineStringField, PolygonField,\n"
            "    MultiPointField, MultiLineStringField, MultiPolygonField,\n"
            "    GeometryCollectionField, RasterField,\n"
            ")\n"
            "from django.db import models\n\n"
            "class Place(models.Model):\n"
            "    name = models.TextField()\n"
            "    geom = GeometryField(srid=4326)\n"
            "    location = PointField()\n"
            "    route = LineStringField(null=True)\n"
            "    area = PolygonField(null=True, blank=True)\n"
            "    points = MultiPointField()\n"
            "    lines = MultiLineStringField()\n"
            "    shapes = MultiPolygonField()\n"
            "    mixed = GeometryCollectionField()\n"
            "    tile = RasterField()\n"
        )
        fields = parse_models_file("shop/models.py", src)[0].fields
        self.assertEqual(
            [(f.name, f.type) for f in fields],
            [
                ("name", "TextField"),
                ("geom", "GeometryField"),
                ("location", "PointField"),
                ("route", "LineStringField"),
                ("area", "PolygonField"),
                ("points", "MultiPointField"),
                ("lines", "MultiLineStringField"),
                ("shapes", "MultiPolygonField"),
                ("mixed", "GeometryCollectionField"),
                ("tile", "RasterField"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
