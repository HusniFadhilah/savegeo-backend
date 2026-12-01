# SamGeo scene segmentation

The imagery viewer runs automatic or text-prompt SamGeo segmentation on the
selected STAC COG or uploaded GeoTIFF, cropped and masked to the AOI. Results
are geographic GeoJSON polygons and are always marked `review_required`; they
are candidate footprints/objects, not confirmed damage. Band indices and
rescale values follow the COG render controls. Without explicit rescale,
non-byte data uses a 2-98 percentile stretch. Processing is limited to 1024
pixels on the longest side.

Install in a dedicated Python environment to keep the existing inference models'
NumPy/scikit-learn versions unchanged:

```powershell
python -m venv .venv-samgeo
.\.venv-samgeo\Scripts\python.exe -m pip install "segment-geospatial>=1.4.2,<2"
```

The worker uses `SAMGEO_PYTHON` when configured, otherwise the backend interpreter
if SamGeo is installed, then `.venv-samgeo`, then the existing development
`.venv-py312-test` environment. On Linux the environment uses `bin/python`.
Alternatively install the backend's `samgeo` extra in a compatible environment.

The first run downloads the official ViT-B checkpoint into
`backend/var/samgeo/checkpoints`. CPU inference may take several minutes. A job
has a 15-minute inference timeout; only one inference runs at a time across API
workers sharing the same filesystem. Persist `var/samgeo` when deploying;
separate hosts need a shared job backend before running this service as a cluster.
After a process crash, the stale lock can be reclaimed after 30 minutes. GeoJSON
results remain in each job's `status.json`; temporary rasters are removed when a
job finishes. Administrators can remove old completed job directories as needed.

Endpoints:

- `GET /api/imagery/samgeo/status`: dependency availability.
- `POST /api/imagery/samgeo/jobs`: JSON `{item_url, asset_key, aoi, mode?, class_label?, prompt?, confidence_threshold?, bands?, rescale?}` or multipart `{file: GeoTIFF, payload: JSON}`.
- `GET /api/imagery/samgeo/jobs/{uuid}`: running, failed, or complete with GeoJSON.

For persistence, an administrator can create an earthquake building
segmentation AnalysisRun and pass the completed GeoJSON in `parameters.features`.
The result remains a candidate until manual review and the normal publication
gate succeeds.

Verification from the backend directory:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_imagery_stac.py
.\.venv\Scripts\python.exe scripts/verify_imagery_stac_samgeo.py --samgeo
```

The live check exercises each frontend preset, TIFF download, nonblank PNG
rendering, and real SAM inference on NAIP imagery in San Francisco. It records
results in `var/imagery-verification.json`. NAIP covers the United States; a local
AOI outside that coverage correctly returns no scenes.

Upstream API: https://samgeo.gishub.org/samgeo/

## Production isolation (T-7)

In production (`SAMGEO_ISOLATION=container`) the API container never runs model
code. It crops the scene, writes `input.tif` and `request.json` into the job
folder under `var/samgeo`, and the `samgeo-runner` service picks the request up,
runs `samgeo_worker.py`, and answers with `result.json`. The two containers share
only `var/samgeo`.

The runner has `network_mode: none`, a read-only root filesystem (`/tmp` is a
tmpfs), all capabilities dropped, `no-new-privileges`, memory/CPU/process limits,
no `.env`, and no database or provider secrets. Because it has no network, model
weights must already be staged under `var/samgeo/checkpoints` (SAM ViT-B and the
Hugging Face cache for Grounding DINO); `HF_HUB_OFFLINE=1` prevents downloads. The
runner re-validates every request (UUID folder inside the job root, regular
`input.tif`, mode allow-list, prompt length, confidence 0-1) because the shared
directory is treated as untrusted input. It refreshes `runner.heartbeat` every
poll; the API answers 503 immediately when the heartbeat is older than 30 seconds
instead of queueing work nobody will run.

Without `SAMGEO_ISOLATION` (development and tests) the worker still runs as a
bounded subprocess with a scrubbed environment, as before.
