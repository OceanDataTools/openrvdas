#!/usr/bin/env python3
"""Read lat/lon from passed records and compare to a geofence loaded at initialization
time. Emit pre-defined messages if lat/lon transition between inside and outside of
fence.

Sample logger that switches modes when the ship enters or leaves an EEZ.
It's the example in the Guide's "Geofencing and Conditional Control",
which says where to put such a logger in a cruise definition.

- The reader is a CachedDataReader: the named, parsed fields only exist
  once parse_data has parsed them, and the UDP broadcast carries raw
  records.
- GeofenceTransform needs signed decimal degrees, negative for south and
  west, so the GPS feeding it should use a _Signed device type: for
  NBP1406's Seapath, NMEA_GPS_INS_Signed, which gives SeapLatitude and
  SeapLongitude.
- GeofenceTransform needs the optional packages geopandas and shapely:
  pip install -e '.[geofence]'. EEZ boundaries in GML format can be
  downloaded from https://marineregions.org/eezsearch.php.
```
readers:
  class: CachedDataReader
  kwargs:
    data_server: localhost:8766
    subscription:
      fields:
        SeapLatitude: {seconds: 0}
        SeapLongitude: {seconds: 0}

transforms:
  - class: GeofenceTransform
    module: logger.transforms.geofence_transform
    kwargs:
      latitude_field_name: SeapLatitude
      longitude_field_name: SeapLongitude
      boundary_file_name: local/my_ship/boundaries/eez.gml
      entering_boundary_message: set_active_mode eez
      leaving_boundary_message: set_active_mode underway

writers:
  - class: LoggerManagerWriter
    module: logger.writers.logger_manager_writer
    kwargs:
      database: django    # or fastapi, for the React console's backend
      allowed_prefixes:
        - 'set_active_mode '
        - 'sleep '
```
Some questions:
- Should messages be emitted when first record is received? That is, when transform
  first fires up, should it send the "entering_boundary_message" if the first record
  it receives indicates it's inside? DECISION: Yes.

NOTE: optional parameter distance_from_boundary is in degrees. Computing the appropriate
value in km/nm is nontrivial and requires figuring out the right UTM projection for each
location and recomputing it for each point and switching when lat/lon moved to a new UTM
projection area, possibly resulting in discontinuities. Simpler and less error-prone
to just require degrees.
"""
import logging
import os
import time

from typing import Union
from logger.utils.das_record import DASRecord  # noqa: E402
from logger.transforms.transform import Transform  # noqa: E402
from logger.utils.optional_package import missing_package_message  # noqa: E402

# geopandas and shapely are optional packages (the 'geofence' extra). Don't
# fail on import if they're missing; only complain if GeofenceTransform is
# actually used (#803).
import_errors = False
try:
    import geopandas as gpd
except ImportError:
    import_errors = True
try:
    from shapely.geometry import Point
except ImportError:
    import_errors = True

# Exported so that callers and tests can check whether geofencing is
# available without having to import geopandas/shapely themselves.
GEOFENCE_ENABLED = not import_errors

import_pandas_errors = False
try:
    import pandas as pd
except ImportError:
    import_pandas_errors = True


################################################################################
class GeofenceTransform(Transform):
    """Class that reads lat/lon from passed records and compare to a geofence loaded at
    initialization time. Emit pre-defined messages if lat/lon transition between inside
    and outside of fence.

    Requires the optional packages geopandas and shapely: pip install -e '.[geofence]'
    """
    # Why this class can't be used here, or None if it can (#803)
    MISSING_PACKAGE = None if GEOFENCE_ENABLED else missing_package_message(
        'GeofenceTransform', ['geopandas', 'shapely'], 'geofence')

    def __init__(self,
                 latitude_field_name,
                 longitude_field_name,
                 boundary_file_name=None,
                 boundary_dir_name=None,
                 distance_from_boundary_in_degrees=0,
                 leaving_boundary_message=None,
                 entering_boundary_message=None,
                 seconds_between_checks=0,
                 **kwargs):
        """
        latitude_field_name
        longitude_field_name
                Field names to read for lat/lon values.# what fields to listen
                to for lat/lon values. Format is assumed to be decimal, with
                negative values representing south latitude and west longitude.

        boundary_file_name
                Path to file from which to load GML boundary definition..

        boundary_dir_name
                Path to directory from which to load multiple GML boundary definitions.

        distance_from_boundary_in_degrees
                Optional distance from boundary to place the fence, in degrees.
                Negative means inside the boundary.

        leaving_boundary_message
                Optional message to emit when boundary is crossed, outbound
        entering_boundary_message,
                Optional message to emit when boundary is crossed, inbound

        seconds_between_checks
                Optional number of seconds to wait between doing checks,
                computation overhead
        """
        if self.MISSING_PACKAGE:
            raise ModuleNotFoundError(self.MISSING_PACKAGE)

        super().__init__(**kwargs)  # processes 'quiet' and type hints

        self.latitude_field_name = latitude_field_name
        self.longitude_field_name = longitude_field_name
        self.leaving_boundary_message = leaving_boundary_message
        self.entering_boundary_message = entering_boundary_message
        self.seconds_between_checks = seconds_between_checks

        # Once we start receiving data, this will either be True or False
        self.last_position_inside = None

        self.last_check = 0  # timestamp: the last time we checked

        if (boundary_file_name and boundary_dir_name
                or not (boundary_file_name or boundary_dir_name)):
            raise ValueError('Please specify a boundary_file_name OR a boundary_dir_name '
                             'containing multiple gml files.')

        eez_data = None

        if boundary_file_name:
            # Load the EEZ data from the GML file
            eez_data = gpd.read_file(boundary_file_name)

        if boundary_dir_name:
            if import_pandas_errors:
                raise ImportError('GeofenceTransform using "boundary_dir_name" requires '
                                  'installation of the pandas packages. Please run "pip '
                                  'install pandas" and retry.')

            # List all GML files in the directory
            gml_files = [os.path.join(boundary_dir_name, file)
                         for file in os.listdir(boundary_dir_name)
                         if file.endswith('.gml')]

            # Initialize an empty list to store GeoDataFrames
            dfs = []

            # Read each GML file into a GeoDataFrame and store it in the list
            for gml in gml_files:
                dfs.append(gpd.read_file(gml))

            # Combine all GeoDataFrames into a single GeoDataFrame
            combined_gdf = gpd.GeoDataFrame(pd.concat(dfs, ignore_index=True), crs=dfs[0].crs)

            # Combine all polygons into a single polygon
            # Handle deprecation of unary_union in newer geopandas/shapely versions
            try:
                union_polygon = combined_gdf.union_all()
            except AttributeError:
                # Fallback for older versions
                union_polygon = combined_gdf.unary_union

            # Convert the union polygon into a GeoDataFrame
            eez_data = gpd.GeoDataFrame(geometry=[union_polygon])

        # Buffer the country's EEZ by distance in degrees
        self.buffered_eez = eez_data.buffer(distance_from_boundary_in_degrees)

    ############################
    def _get_lat_lon(self, record: Union[DASRecord, dict]):
        """If the DASRecord or dict contains a lat/lon pair, return it as a tuple,
        otherwise return (None, None)."""

        if type(record) is dict:
            # Is it a simple dict with lat/lon defined at the top level?
            lat = record.get(self.latitude_field_name, None)
            lon = record.get(self.longitude_field_name, None)
            if lat is not None and lon is not None:
                return (lat, lon)

            # Is it a dict with a 'fields' subdict?
            if record.get('fields') is not None:
                lat = record['fields'].get(self.latitude_field_name, None)
                lon = record['fields'].get(self.longitude_field_name, None)
                if lat is not None and lon is not None:
                    return (lat, lon)

            # No lat/lon pairs we can find in this dict
            return (None, None)

        # Maybe they've passed us a DASRecord
        if type(record) is DASRecord:
            lat = record.fields.get(self.latitude_field_name, None)
            lon = record.fields.get(self.longitude_field_name, None)
            if lat is not None and lon is not None:
                return (lat, lon)
            else:
                return (None, None)

    # Define a function to check if a point is within N nautical miles of the geofenced area
    def _is_inside_boundary(self, lat, lon):
        # Note that Point() takes longitude as first arg, not latitude
        point = Point(lon, lat)
        return self.buffered_eez.contains(point).any()

    ############################
    def transform(self, record: Union[DASRecord, dict]):
        """Look for the named lat/lon fields in the passed dict. If the previous
        lat/lon pair was on one side of the geofence and this lat/lon pair is on
        the other, return the appropriate string defined in either
        leaving_boundary_message or entering_boundary_message. Otherwise, return
        None.

        record
                A DASRecord, dict of {field_name: field_value} pairs, or a list of
                DASRecords/dicts in which to look for the specified latitude_field_name
                and longitude_field_name.
        """
        # See if it's something we can process, and if not, try digesting
        if not self.can_process_record(record):  # BaseModule
            return self.digest_record(record)  # BaseModule

        # If we've checked too recently, skip check. Note that because this decision
        # is made for computational efficiency rather than data efficiency, it is made
        # based on system time, not the timestamp of the record.
        now = time.time()
        time_since_last = now - self.last_check
        if self.seconds_between_checks and time_since_last < self.seconds_between_checks:
            logging.debug(f'Only {time_since_last} seconds since last GeofenceTransform check; '
                          f'less than the {self.seconds_between_checks} required.')
            return None

        # Does this record have a lat/lon?
        (lat, lon) = self._get_lat_lon(record)
        if lat is None or lon is None:
            return None

        # We have a lat and lon, so we're going ahead and checking
        self.last_check = now

        is_inside = self._is_inside_boundary(lat, lon)
        if is_inside == self.last_position_inside:
            return None

        self.last_position_inside = is_inside
        if is_inside:
            logging.info('GeofenceTransform entered boundary')
            logging.info(f'Issuing message: {self.entering_boundary_message}')
            return self.entering_boundary_message
        else:
            logging.info('GeofenceTransform exited boundary')
            logging.info(f'Issuing message: {self.leaving_boundary_message}')
            return self.leaving_boundary_message
