"""Land targets: find land worth farming and track the approach to its owner.

scan.py finds candidate parcels (ParcelMap BC, the ALR, Sentinel-2 summer greenness from
landuse.py), frost.py scores them one at a time through the parcel-job queue, store.py keeps
them with the outreach history, and api.py serves the tracker at /targets/.

Owner names and mailing addresses live only in the tracker database under
$VTA_DATA_DIR/targets/, which is never under output/ (served publicly) and never in git.
"""
