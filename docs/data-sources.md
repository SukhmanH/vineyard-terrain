# Data sources for the parcel path

Every source below was checked with a live call before code was built on it (October 2026).
Field names in the code are the ones seen in these responses; nothing is guessed. Trimmed
copies of the responses used by the tests live in `tests/fixtures/`.

The server may only reach the HTTPS hosts in `backend/pipeline/net.py` (`ALLOWED_HOSTS`):
the object store, the DataBC WFS and the BC Address Geocoder for the parcel path, plus the
Earth Search STAC API and its Sentinel-2 bucket for the land-targets scan (checked live in
November 2026, sections at the end). NRCan is reached once, by hand, by the CLSS import
(`backend/pipeline/clss.py`).

## LidarBC object store

`https://nrs.objectstore.gov.bc.ca/gdwuts`, public, S3 ListObjects **v1** XML.

- Keys: `<block>/<sheet>/<year>/<product>/<file>`, e.g.
  `082/082e/2024/dem/bc_082e023_1_2_1_xli1m_utm11_20240721_20240726.tif`.
- Products under a year: `dem`, `dsm`, `pointcloud`, `orthophoto`. Only `dem` (bare earth)
  is ever analyzed. `dsm` is fetched only as a DEM's twin for the informational canopy
  height. **DEM file names carry no `_dtm` suffix**, so the product comes from the path.
- Folder markers are objects too: `082/082e/2024/dem/_$folder$` (size 0). They are skipped.
- Paging: `IsTruncated` plus `Marker`. Without a `delimiter`, no `NextMarker` comes back,
  so the last key of a page is the next marker. 1,000 keys per page.
- `?prefix=082/082e/&delimiter=/` lists the delivery years as `CommonPrefixes`.

```xml
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Name>gdwuts</Name>
<Prefix>082/082e/2024/dem/</Prefix><Marker></Marker><MaxKeys>3</MaxKeys>
<IsTruncated>true</IsTruncated>
<Contents><Key>082/082e/2024/dem/bc_082e002_1_1_2_xli1m_utm11_20240721_20250719.tif</Key>
<LastModified>2026-05-07T23:28:22.627Z</LastModified>
<ETag>"8f44b012193b24a366305f463324d9d8"</ETag><Size>8786803</Size>...</Contents>
```

ETags of small files are plain MD5s, so whole-tile downloads are verified against them.
Multipart uploads have `md5-N` ETags (the 2018 mapsheets) and are only size-checked.

### What 082e holds (October 2026)

| Year | DEM files | Size | Naming and shape | CRS |
|---|---|---|---|---|
| 2017 | 351 | 1.5 GB | 1:2,500 tiles, `bc_082e003_1_4_4_xl1m_17603.tif`, `bc_082e053_1_3_2_xl1m_utm11_170606.tif`; 512 px tiles, deflate, overviews | EPSG:26911 (NAD83 / UTM 11N, no vertical CRS) |
| 2018 | 60 (47 names) | 10.3 GB | sheet-only names, `bc_082e003_xli1m_utm11_2018.tif`; 13 names also have a different `... (2).tif` (e.g. 96 MB vs 253 MB, different footprints); sizes range from one tile to a whole mapsheet | EPSG:2955 |
| 2019 | 41 | 20.6 GB | whole 1:20,000 mapsheets, `bc_082e002_xli1m_utm11_2019.tif` 15108 x 11737, striped, uncompressed (~709 MB) | EPSG:2955 |
| 2022 | 1 | 0.3 GB | whole mapsheet `bc_082e095_xli1m_utm11_2022.tif`, DSM twin | |
| 2024 | 2,056 | 15.9 GB | 1:2,500 tiles, `..._xli1m_utm11_20240721_20240726.tif`; some reprocessed as `..._20240721_20250719.tif`; DSM twins `..._dsm.tif` | EPSG:6654 |
| 2025 | 3,454 | 27.3 GB | 1:2,500 tiles, `..._20250726_20250726.tif`, DSM twins | EPSG:6654 |

- EPSG:6654 is **NAD83(CSRS) / UTM 11N + CGVD2013 height**: the 2024/25 heights are on
  CGVD2013, and the 2017 files declare no vertical datum. Expect real elevation steps where
  2017 meets 2024/25, which is what the seam check (`SEAM_MAX_STEP_M = 0.15`) catches.
- PROJ as bundled here applies no shift between NAD83 (26911) and NAD83(CSRS) (2955, 6654):
  both transform to identical BC Albers coordinates.
- 2024/25 tiles: about 1910 x 1489 at 1 m, striped one row per strip, LZW, no overviews,
  ~8 MB. Valid data is clipped to the BCGS cell (~252 ha of the ~284 ha bbox), so adjacent
  tiles abut and do not overlap.
- Inside 2017, 2024 and 2025 each tile stem occurs once. Across years the same footprint
  repeats (2017 and 2024 often both cover a cell).
- Headers read over GDAL `/vsicurl/` take 0.1 to 0.7 s, so the index reads every DEM header
  (the footprint, CRS and size come from the file, never the name).

The six properties sit on: Upper Bench 082E053112 (2017, 2024), Naramata 082E053312 (2017,
2024), Rust 082E013113 (2017), Tucelnuit 082E023121 (2017, 2024), Hwy 97 082E013112 (2017),
Cassini 082E013121 (2017). 2025 covers none of them.

## DataBC WFS

`https://openmaps.gov.bc.ca/geo/pub/wfs`, WFS 2.0.0, `outputFormat=application/json`,
`srsName=EPSG:3005`.

**Paging:** `startIndex` without `sortBy` is HTTP 400, and `sortBy` (OBJECTID or
PMBC_PP_SYSID) on the parcel layer runs into a 504 gateway timeout at 60 s. Unsorted spatial
queries answer in ~0.3 s. So parcel queries are one bounded page (`count`), and a response
whose `numberMatched` is over `count` is an error rather than a silently short list.

**PID lookups use `PID`, not `PID_FORMATTED`.** `PID='012525499'`, `PID_NUMBER=12525499` and
`PARCEL_NAME='012525499'` answer in 0.1 to 0.2 s; `PID_FORMATTED='012-525-499'` is not
indexed and times out at 60 s.

All queries are a point, a `DWITHIN` radius or a `BBOX`, in EPSG:3005, so URLs stay short
whatever the parcel's vertex count. Strata common property comes back with no PID and
`OWNER_TYPE` Unclassified (`PARCEL_CLASS` Building Strata); rights of way are
`PARCEL_CLASS` Interest with `PARCEL_NAME` "Statutory RoW".

### BCGS 1:2,500 grid

`pub:WHSE_BASEMAPPING.BCGS_2500_GRID`. DescribeFeatureType: `MAP_TILE`,
`MAP_TILE_DISPLAY_NAME`, `FCODE`, `GEOMETRY`, `OBJECTID`, `FEATURE_AREA_SQM`,
`FEATURE_LENGTH_M`. Tile `bc_082e053_1_3_2` is `MAP_TILE = "082E053132"`,
`MAP_TILE_DISPLAY_NAME = "82E.053.1.3.2"`, about 251.6 ha. Used only as a cross-check:
footprints come from the GeoTIFF headers because the 2018/2019/2022 names do not encode
1:2,500 tiles.

### ParcelMap BC parcels

`pub:WHSE_CADASTRE.PMBC_PARCEL_POLY_SV`. DescribeFeatureType: `PMBC_PP_SYSID`,
`PARCEL_NAME`, `PLAN_NUMBER`, `PIN`, `PID`, `PID_FORMATTED`, `PID_NUMBER`, `PARCEL_STATUS`,
`PARCEL_CLASS`, `OWNER_TYPE`, `PARCEL_START_DATE`, `MUNICIPALITY`, `REGIONAL_DISTRICT`,
`WHEN_UPDATED`, `FEATURE_AREA_SQM`, `FEATURE_LENGTH_M`, `SHAPE` (geometry), `OBJECTID`.

Values seen in a 2,000-parcel south Okanagan sample:

- `OWNER_TYPE`: Private 1587, Unclassified 290, Local Government 84, Crown Provincial 27,
  Untitled Provincial 9, Crown Agency 2, Federal 1.
- `PARCEL_CLASS`: Subdivision 1651, Interest 245, Road 57, Building Strata 36, Park 5,
  Return To Crown 3, Crown Subdivision 1, Part of Primary 1, Primary 1.

```json
{"type":"Feature","geometry":null,"properties":{"PMBC_PP_SYSID":4915276,
 "PARCEL_NAME":"012525499","PLAN_NUMBER":"KAP307","PID_FORMATTED":"012-525-499",
 "PARCEL_STATUS":"Active","PARCEL_CLASS":"Subdivision","OWNER_TYPE":"Private",
 "MUNICIPALITY":"Penticton, The Corporation of the City of","FEATURE_AREA_SQM":36451.3914}}
```

**Reserve land:** a point on the Black Sage bench returns `PARCEL_NAME "PART: See
PIN13431860"`, `PLAN_NUMBER "4TRIR_IR_OSOYOOS"`, `PARCEL_CLASS "Part of Primary"`,
`OWNER_TYPE "Federal"`, 32,069 ac: Osoyoos IR 1 is one polygon with no internal lots or
leases, as expected. A point west of the river channel at Penticton returns another single
Federal "Part of Primary" polygon (36,126 ac, plan `11TRIR_IR_OSOYOOS`): the "OSOYOOS" in
plan numbers is the Osoyoos Division land district, not the reserve.

## BC Address Geocoder

`https://geocoder.api.gov.bc.ca/addresses.json`, no key needed. Parameters used:
`addressString`, `maxResults`, `outputSRS=3005` (integer metres), `locationDescriptor=parcelPoint`.

Fields read from `features[].properties`: `fullAddress`, `score`, `matchPrecision`,
`precisionPoints`, `faults` (`[{value, element, fault, penalty}]`), `localityName`,
`locationDescriptor`, `locationPositionalAccuracy`.

```json
{"fullAddress":"1056 Naramata Rd, Penticton, BC","score":100,"matchPrecision":"CIVIC_NUMBER",
 "precisionPoints":100,"faults":[],"localityName":"Penticton","locationDescriptor":"parcelPoint",
 "locationPositionalAccuracy":"high"}
```

Only `CIVIC_NUMBER` matches with `score >= 90` and no LOCALITY fault are accepted. The case
that proves score alone is not enough: `4798 Okanagan Hwy, Oliver, BC` (Cassini) comes back
as `4798 Hwy 97, Peachland, BC`, score 87, `BLOCK`, faults `LOCALITY:missing`,
`STREET_NAME:isHighwayAlias`, ~70 km from the property. `70 Upper Bench Rd` matches
`70 Upper Bench Rd S` at 98 with `STREET_DIRECTION:missing`, which is fine.

The geocoder's parcels resource is restricted to BC ministries, so parcels come from the WFS.

## NRCan Canada Lands (CLSS)

Reserve lots are not in ParcelMap BC. NRCan publishes per-reserve cadastral shapefiles on
`ftp://ftp.nrcan.gc.ca/ess/sgb_pub/sgb_datasets/bc/`. The folder names are not the reserve
short names: `OSOYOOS_1` does not exist.

- `OSOYOOS_INDIAN_RESERVE_NO_1/OSOYOOS_INDIAN_RESERVE_NO_1_SHP.zip`, 2,060,332 bytes, Sep 21
- `PENTICTON_1/PENTICTON_1_SHP.zip`, 3,113,356 bytes, Oct 12

Also present: `OSOYOOS_3`, `PENTICTON_2`, `PENTICTON_3A`, and DWG and French/English copies.
Downloaded once into `data/clss/` with the Open Government Licence - Canada notice (see
`data/clss/README.md` and `backend/pipeline/clss.py`).

Each zip holds eleven layers (`Administrative_Area`, `Ancillary_Line`, `Condo_Eng`,
`Easement`, `Land_Parcel`, `Land_Parcel_Boundary`, `Land_Parcel_Retired`,
`Land_Parcel_Unresolved`, `Plan_Envelope`, `Reference_Point`, `Surveys_in_Progress`), in
`NAD_1983_CSRS_UTM_Zone_11N` with UTF-8 attributes. The lots are `Land_Parcel`:

| Reserve | Lots | Area | Fields |
|---|---|---|---|
| Osoyoos IR 1 | 925 | 32,158 ac (ParcelMap BC: 32,069) | `PIN` (unique), `DESIGNATOR` ("LOT 395", "ROAD R\W", "LANE"), `REMAIN_IND`, `PLAN_NUM` ("113152 CLSR BC"), `ADMIN_CODE`, `REMARKS`, `PCL_CLASS` ("Inside Canada Lands"), `PCL_STATE` ("Active"), `REG_PIN` |
| Penticton IR 1 | 1,220 | 47,898 ac | same fields |

The lot under the Black Sage test point is 26,076 ac: the unsubdivided remainder of the
reserve. Lots over 2,000 ac are never offered as a listing's parcel; a drawn boundary is
asked for instead.

## Land targets: Sentinel-2 through Earth Search

`https://earth-search.aws.element84.com/v1/search`, STAC API, public, no key. Searched with
GET (`collections`, `bbox` in degrees, `datetime`, `limit`); further pages are the `next`
link, also a GET, and only links back to the same `/search?` are followed.

- **Collection `sentinel-2-c1-l2a`** (Collection 1: one processing baseline for the whole
  archive, so summers compare). **It has no summer 2022 over the valley**: 0 items for July and
  August 2022 over Oliver, against 50 in the older `sentinel-2-l2a`. The scan reads eight
  summers so that seven have data, and does not mix in the older collection, which has a
  different host and offset rules.
- Over Oliver each date comes twice, as tiles `11ULQ` (UTM 11, `proj:epsg` 32611) and `10UGV`
  (UTM 10). 11ULQ reaches west only to about -119.75°, enough for Summerland to Osoyoos
  but not Keremeos. Reads are warped onto one UTM 11 grid per area: the UTM 11 tile first, then
  the other tile for anything it did not cover.
- Summer 2025 over the Oliver box: 60 items, about 30 dates from S2A, S2B and S2C. Tile-level
  `eo:cloud_cover` ranged from 0 to 92 %: 31 Aug 2025 was 90-92 % (the recorded fixture),
  11 Aug was 0-1.4 %.

Fields read (`landuse.parse_item`): `id` (`S2B_T11ULQ_20250811T185350_L2A`: satellite, tile,
sensing time; the two tiles of one pass share the time), `properties.eo:cloud_cover`,
`properties.proj:epsg`, and `assets.{blue,red,nir,scl}.href` with `assets.red.raster:bands`:

```json
{"red": {"href": "https://e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com/sentinel-2-c1-l2a/11/U/LQ/2025/8/S2B_T11ULQ_20250811T185350_L2A/B04.tif",
         "raster:bands": [{"nodata": 0, "data_type": "uint16", "spatial_resolution": 10,
                           "scale": 0.0001, "offset": -0.1}]},
 "scl": {"href": ".../S2B_T11ULQ_20250811T185350_L2A/SCL.tif",
         "raster:bands": [{"nodata": 0, "data_type": "uint8", "spatial_resolution": 20}]}}
```

### Scene files

`https://e84-earth-search-sentinel-data.s3.us-west-2.amazonaws.com`, public Cloud-Optimized
GeoTIFFs, read over GDAL `/vsicurl/` with `tiles.GDAL_ENV`. A windowed read of three bands for
2 km² took about 2 s. Every URL must match `landuse.HREF_RE` (this bucket, this collection,
the item's own folder, B02/B04/B08/SCL) before GDAL opens it.

- 10 m bands `B02` (blue), `B04` (red), `B08` (NIR): 10980 x 10980, uint16, origin (300000,
  5500020) in EPSG:32611. The scan grid snaps to 10 m in the same CRS, so UTM 11 tiles map one
  to one.
- **Reflectance = DN × 0.0001 − 0.1**; DN 0 is no data. Leaving out the −0.1 offset would pull
  every NDVI toward zero.
- `SCL` (20 m, uint8): the cells kept are 4 vegetation, 5 not vegetated, 6 water and
  7 unclassified. Clouds (8, 9), cirrus (10), cloud shadow (3), dark areas (2), snow (11) and
  defects (0, 1) are masked.

Contains modified Copernicus Sentinel data; the tracker page shows the attribution line.

## Land targets: the ALR and parcel counts (DataBC WFS)

Same WFS as above.

- **ALR**: `pub:WHSE_LEGAL_ADMIN_BOUNDARIES.OATS_ALR_POLYS`, fields `ALR_POLY_ID`, `STATUS`,
  `FEATURE_CODE`, `GEOMETRY`, `OBJECTID`, `FEATURE_AREA_SQM`, `FEATURE_LENGTH_M`. Over the
  Oliver box it returned 6 polygons (132 KB), all `STATUS = 'ALR'`, one of them 94 km². The
  layer is fetched once per area and intersected with the parcels locally.
- **Counts**: `resultType=hits` on the parcel layer returns only
  `numberMatched="N" numberReturned="0"` (XML, even without `outputFormat`). The Oliver box
  matched 4,163 parcels in 1.3 s, and a 1 km box in town 561 (the recorded fixture). The scan
  counts a box first and splits it into quarters while it holds more than one page (200).
- The `BBOX` filter matches a parcel whose envelope touches the box, so a parcel belongs to an
  area only if its representative point is inside.

## Land targets: calibration of the land-use rules (November 2026)

These are a screen, not a survey. The thresholds in `landuse.py` come from these checks:

- **Our six vineyards** (PIDs from the Hermes `reference_properties`), 2020-2026: at
  NDVI ≥ 0.35, five were 88-96 % green in most summers. Naramata, a sparse block, had a median
  NDVI of 0.28-0.39 and was only 29-64 % green; Hwy 97 dropped to 44 % in 2024, the summer after
  the freeze. At NDVI ≥ 0.30 all six read as farmed. **Green is NDVI ≥ 0.30.**
- **The Oliver box, summer 2025** (3.0 M clear cells): a dry mode peaking at NDVI 0.20-0.25,
  with a tail past 0.30 (shrubs, pine, riparian ground), and irrigated land at 0.40-0.85.
- **Sub-box east of Oliver** (Black Sage, Tucelnuit, 2,532 parcels, 219 candidates), checked
  against Esri imagery:
  - The first rules called a greenhouse complex, two hoop-house operations and an industrial
    yard idle. The cells ≥ 0.12 in blue reflectance separated them:

    | Parcel | Median blue | Cells ≥ 0.12 |
    |---|---|---|
    | Greenhouse complex | 0.16 | 84 % |
    | Industrial yard | 0.15 | 78 % |
    | Hoop houses (one) | 0.11 | 41 % |
    | Hoop houses (the other, dark covers) | 0.09 | 15 % |
    | Bare fallow field | | ≤ 1 % |
    | Vineyards | | 0-8 % |

    **Bright cells (blue ≥ 0.13) are never idle**, and a parcel ≥ 25 % bright and not farmed is
    **built**.
  - A bare fallow field between two vineyards (3.3 ac, 78 % green in 2019, 2-24 % since 2023)
    lost its idle block to noise when idle meant "brown in both recent summers". Using **the
    mean NDVI of the last two summers < 0.28** recovers 3.1 of its 3.3 acres, while Naramata
    keeps 1.1 acres and Rust 0.2, both under the 2-acre bar.
  - After both changes the sub-box gave:

    | Status | Parcels |
    |---|---|
    | lapsed | 1 (the fallow field) |
    | partial | 4 |
    | green | 209 |
    | built | 3 (the greenhouse complex, the first hoop houses, the yard) |
    | minor | 2 |

    Known misses: the dark-covered hoop houses still read as partial, and a river and wetland
    strip reads as green. The tracker lets the family recategorize either.

## Not used

The community STAC collection `stac-elevation-bc` at `https://images.a11s.one` was not needed:
the object store listing plus headers is the source of truth.
