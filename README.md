# OAI CSI logging (SRS channel estimates, per RB)

Patches OpenAirInterface's gNB (`nr-softmodem`) so that every SRS channel estimate
computed by the PHY is written, per UE / RX antenna / SRS port / resource block,
to a CSV file inside the gNB container. A Streamlit application is provided to
analyse the CSV offline.

Current version: **logger v3.1**, **visualizer v9.0** (v8.8 is kept: the live views of
nador and 5g_ansible download it by name).

## Repository layout

| Path | Content |
|---|---|
| `v3-flexible/src`, `v3-flexible/include` | Logger library (ring buffer, flush thread, CSV writer, env-var config) |
| `v3-flexible/patch_srs_ul_v3.sh` | Inserts the logger call in `nr_srs_rx_procedures()` (`phy_procedures_nr_gNB.c`) |
| `v3-flexible/patch_srs_p0.sh` | Sets the p0 of the SRS (`nr_radio_config.c`, hardcoded -80 dBm) to the PUSCH `p0_NominalWithGrant` of the gNB configuration + `SRS_P0_OFFSET` (0 dB by default), so that the SRS estimates stay below the int16 limit when the UE sends data |
| `v3-flexible/apply_csi_v3_cmake.sh` | Links `libcsi_logging_v3.a` / json-c into `nr-softmodem` |
| `v3-flexible/patch_csi_init_main_v3.sh` | Adds the logger header to `nr-softmodem.c` |
| `v3-flexible/patch_oai_yaml_int8.sh` | Independent fix: yaml-cpp int8/uint8 misparse (RedCap r17, `ul_max_mcs`), only needed with yaml-cpp < 0.7 (Rocky/EL9); not used by the Ubuntu images (yaml-cpp 0.8) |
| `v3-flexible/test/` | Host-side tests (no OAI build needed) |
| `docker/Dockerfile.build.csi.v3.ubuntu` | `ran-build-csi` image: patches + builds OAI with the logger |
| `docker/Dockerfile.build.fhi72.csi.v3.ubuntu` | `ran-build-fhi72-csi` image: `ran-build-fhi72` + logger, gNB rebuilt with the 7.2 transport |
| `docker/make_csi_dockerfile.py` | Writes the Dockerfiles of the final `-csi` images (`oai-gnb-csi`, `oai-gnb-aw2s-csi`, `oai-gnb-fhi72-csi`) from the OAI ones of the tag being built |
| `visualizer/` | Streamlit analysis app + `requirements.txt` |
| `tools/csi_diag.py` | Offline per-UE diagnosis of the frequency profile (level, tilt, ripple, delay, PDP) |

The directory name `v3-flexible/` and the Dockerfile and script names are used as-is by
[duranta-images](https://github.com/ifran-project/duranta-images) (see below): do not rename them without updating
its `build.sh`.

## How the images are built (duranta-images)

`build.sh` of duranta-images clones the Duranta `openairinterface5g` at tag `RAN_TAG` (e.g. `2026.w49`), then, from
this repository (pinned to a commit):

```bash
cp oai-csi-logging/docker/Dockerfile.build.csi.v3.ubuntu      docker/Dockerfile.build.csi.ubuntu
cp oai-csi-logging/docker/Dockerfile.build.fhi72.csi.v3.ubuntu docker/Dockerfile.build.fhi72.csi.ubuntu
# Final images: the OAI Dockerfiles of RAN_TAG, with the CSI build image, the json-c runtime and /data/csi
M=oai-csi-logging/docker/make_csi_dockerfile.py
$M docker/Dockerfile.gNB.ubuntu       docker/Dockerfile.gNB.csi.ubuntu       --build-image ran-build-csi       --target oai-gnb-csi
$M docker/Dockerfile.gNB.aw2s.ubuntu  docker/Dockerfile.gNB.aw2s.csi.ubuntu  --build-image ran-build-csi       --target oai-gnb-aw2s-csi
$M docker/Dockerfile.gNB.fhi72.ubuntu docker/Dockerfile.gNB.fhi72.csi.ubuntu --build-image ran-build-fhi72-csi --target oai-gnb-fhi72-csi
cp -r oai-csi-logging/v3-flexible .
cp oai-csi-logging/v3-flexible/{patch_srs_ul_v3.sh,apply_csi_v3_cmake.sh,patch_csi_init_main_v3.sh} .
docker build --target ran-build-csi    --tag ran-build-csi:latest       --file docker/Dockerfile.build.csi.ubuntu .
docker build --target oai-gnb-csi      --tag oai-gnb-csi:$RAN_TAG       --file docker/Dockerfile.gNB.csi.ubuntu .
docker build --target oai-gnb-aw2s-csi --tag oai-gnb-aw2s-csi:$RAN_TAG  --file docker/Dockerfile.gNB.aw2s.csi.ubuntu .
# 7.2 fronthaul: after the ran-build-fhi72 image of the oai-gnb-fhi72 job (same DPDK / xran)
docker build --target ran-build-fhi72-csi --tag ran-build-fhi72-csi:latest     --file docker/Dockerfile.build.fhi72.csi.ubuntu .
docker build --target oai-gnb-fhi72-csi   --tag oai-gnb-fhi72-csi:$RAN_TAG     --file docker/Dockerfile.gNB.fhi72.csi.ubuntu .
```

The final `-csi` Dockerfiles are generated, not kept here: they follow the OAI Dockerfiles of each tag (runtime
packages, library versions such as the UHD 4.11 of 2026.w49). `make_csi_dockerfile.py` stops with an error when an
OAI Dockerfile no longer has the expected structure (one `FROM ran-build*:latest AS gnb-build`, a final stage, one
`ENTRYPOINT`). The images are based on Ubuntu 24.04, like the OAI `*.ubuntu` Dockerfiles. The Rocky 9 Dockerfiles
(`*.v3.rocky`, images up to 2026.w48) are in the history, last in commit `c19ca8f`.

`Dockerfile.build.fhi72.csi.v3.ubuntu` starts from `ran-build-fhi72:latest`, so it must
run after the job that builds it; pass `--build-arg XRAN_LOCATION=...` if libxran is
not in `/opt/phy/fhi_lib/lib` there.

`Dockerfile.build.csi.v3.ubuntu` builds the library, copies the sources into
`openair1/PHY/NR_ESTIMATION/csi_v3_support/`, applies the patch scripts (each one
verifies its own result and fails the build otherwise) and builds OAI.

Source-level checks (patch anchors, variables in scope at the insertion point,
SRS buffer layout, compiler flags) were done on OAI tags 2026.w15, w20, w37 and
w38. Run-time validation must be redone on the testbed for each new tag.

## Enabling logging

The `-csi` images are selected by `oai5g-rru` when `CSI_ENABLED=true`
(`ansible-playbook ... -e csi_logger_enabled=true` in `5g_ansible`), which also
forces `do_SRS: periodic` and `do_CSIRS: 1` in the gNB configuration. With Benetel
RUs (`benetel1`, `benetel2`), the `oai-gnb-fhi72-csi` image is used and the
`oai-gnb-fhi-72` / `oai-du-fhi-72` charts set the variables below (`csi:` section of
their values). The logger starts at the first SRS it receives. Environment variables read by the logger:

| Variable | Default | Meaning |
|---|---|---|
| `CSI_OUTPUT_DIR` | `/data/csi` | Output directory; file `csi_per_rb.csv` (truncated at start) |
| `CSI_GRANULARITY` | `rb` | `rb` (average of the 12 subcarriers, complex) or `subcarrier` |
| `CSI_ANTENNA_SELECTION` | `all` | `all` or a comma list of RX antenna indices, e.g. `0,1` |
| `CSI_PORT_SELECTION` | `all` | `all` or a comma list of SRS port indices |
| `CSI_SUBCARRIER_SAMPLING` | `1` | Keep 1 subcarrier out of N (`subcarrier` granularity only) |
| `CSI_FLUSH_CORE` | `32` | CPU core the flush thread is pinned to; it must belong to the container cpuset, otherwise the thread is not pinned (warning in the gNB log). The fhi-72 charts accept `auto` = last CPU of the cpuset |
| `CSI_INCLUDE_HEADER` | `true` | Write the JSON + column header |

## CSV format (v3.1)

```
# TIMESTAMP: 2026-09-24 08:09:26
# { "granularity": "rb", "nb_antenna_rx": 2, "nb_ports_tx": 1, ..., "format_version": "3.1",
#   "ofdm_symbol_size": 1536, "first_carrier_offset": 900, "bwp_start": 0, "bwp_size": 106,
#   "nb_symb_srs": 1, "srs_symbols": "averaged", "rb_index": "carrier CRB (DC-centred buffer offset applied)",
#   "timestamp": "UTC, taken at flush time = end of the batch that follows the marker",
#   "flush_period_s": 5, "columns": [ "frame", "slot", "rnti", "ant_rx", "port_tx", "rb", "real", "imag" ] }
frame,slot,rnti,ant_rx,port_tx,rb,real,imag
348,3,0xcb81,0,0,0,-812,415
...
# TIMESTAMP: 2026-09-24 08:09:31
...
```

- One row per (SRS occasion, RX antenna, SRS port, RB). `real`/`imag`: int16 channel
  estimate (OAI fixed point), averaged over the 12 subcarriers of the RB and over
  the SRS symbols. In `subcarrier` granularity a `sc` column (0..11) follows `rb`.
- `rb` is the carrier CRB index. RBs of the BWP outside the SRS bandwidth are 0.
- `frame` wraps every 1024 frames: use the timestamps for time axes.
- The JSON header and the column line are written once, at the first flush. The
  `columns` list is authoritative.
- A `# TIMESTAMP:` marker (UTC, 1 s resolution) is written at each flush (every
  5 s) **before** the rows buffered since the previous flush: rows after marker *k*
  were acquired between markers *k-1* and *k*.
- `# DROPPED: n` appears if the ring buffer (1M rows) was full; rows were lost.
- The number of RX antennas can differ between SRS PDUs (since OAI w37 it is
  `srs_parameters_v4.num_ul_spatial_streams_ports`); `nb_antenna_rx` in the JSON is
  the value of the first SRS.

### Files written by logger v3 (before v3.1)

Known defects, handled by visualizer v8.7 where possible:

- RB index missing the DC-centred buffer offset `first_carrier_offset - FFT/2`: the
  first RBs contain guard-band zeros and the top RBs are missing (11 RB for 106 PRB
  with `-E`, 18 RB + 10 subcarriers for aw2s 133 PRB). When the offset is not a
  multiple of 12, each logged RB mixes two real RBs and cannot be realigned. Use the
  guard-band correction of v8.7 (FFT size + carrier N_RB, see `Init: N_RB_DL ...,
  ofdm_symbol_size ...` in the gNB log).
- Only port 0 logged; JSON + header repeated at every flush; markers in the pod
  local time; single-antenna files have 6 columns (no `ant_rx,port_tx`).

## Visualizer

```bash
pip install -r visualizer/requirements.txt
streamlit run visualizer/streamlit_csi_visualizer_v9.0.py --server.maxUploadSize 4000
```

Upload a `csi_per_rb.csv` (v3 or v3.1). The whole file is loaded in memory:
parsing takes about 160 bytes per row (measured), i.e. ~2 GB of RAM for 10 M rows
plus the uploaded file itself.

`subcarrier` granularity files (v3.1, `sc` column declared in the JSON `columns`) are
accepted; v3 subcarrier files (column not declared) are still refused. A "Resolution"
choice appears in the sidebar:
- RB: each RB is the complex mean of its logged subcarriers; all views unchanged.
- Subcarrier: frequency axis = `12*rb + sc`. Subcarriers that are not logged
  (`CSI_SUBCARRIER_SAMPLING`, or the SRS comb in OCUDU files, which only carry the
  pilots) are gaps in the profiles; the heatmaps show only the subcarriers with data,
  with ticks giving the real `12*rb + sc` index.
A subcarrier file has up to 12x the rows of an RB file: a warning is shown above 20 M rows.

v9.0 organises the analysis in eight tabs, in the order of a first analysis, each with a
one-sentence summary, the formulas, how to read the figures and typical cases (written so
that a student can use it):

| Tab | Content | Replaces (v8.8) |
|---|---|---|
| Start here | automatic key findings, data health per UE (SRS period, missed occasions, pauses, presence), gaps, guide and glossary | Summary, gap table |
| UEs | level of every UE over time (dB), frequency response, level CDF, per-UE table | — |
| Frequency | response with 10–90 % and min–max bands, weak RBs, variability specific to each RB | Per-RB, RB Noise, Slot RB |
| Heatmap | RB × time, one panel per UE / slot / antenna, one colour scale, dB, no smoothing | Heatmap Mag |
| Time | level per time bin with 5–95 % band, histogram, spectrum, glitches (per-RB robust) | Timeline, Time Anomalies, Slot Temporal, Distribution |
| Channel | power delay profile, coherence bandwidth, temporal correlation | Multipath |
| Timing & phase | delay from the phase slope (clock drift, timing advance), residual phase stability, map and linearity | Phase Heat, Phase Analysis |
| Antennas, ports & slots | branches compared within each UE: level, Δ dB, CV, PAPR, Mann-Whitney, response per antenna | MIMO, Antenna Diag, Slot Quality |

Views removed: redundant ones (four plots of the same per-RB statistics, boxplot and KDE
next to the histogram and the CDF, violin next to the CDF) and misleading ones (the raw
phase rotates from one SRS occasion to the next, so its spread looks uniform; a global IQR
outlier detector flagged the dips of the channel).

It is not tied to a scenario: any number of UEs; one file per RAN node (the CSI of a gNB or
of a DU); a section file or the full file of a run (`fetch_full`). Time axes show the clock
time of the CSI markers at round times, so that the curves can be matched afterwards with the
steps of the experiment; a `csi_windows.json` of the nador / 5g_ansible collection can also be
loaded to shade them. Times are known per flush batch (5 s): presence and pause durations are
accurate to about ±5 s. The parser now bounds each batch to one flush period: the logger
writes no marker for an empty flush, and a pause in the logging used to be spread over the
next batch. Memory is dominated by the parser (~200 bytes per row measured with v9.0, e.g.
1.6 GB for 5.5 M rows); the v9.0 analysis adds a few seconds.
Files of the OCUDU logger (`"source": "ocudu-srs"`, float I/Q) are read the same way.

Live mode (v8.8) follows a CSV that is being appended, e.g. the copy made on the
monitor node by `playbooks/csi_live.yml` of 5g_ansible:

```bash
streamlit run visualizer/streamlit_csi_visualizer_v8.8.py -- --live /path/csi_per_rb.csv --window 120 --refresh 10
```

- Only complete flush batches are shown (a batch is complete when the next marker
  arrives): the view lags by up to one flush period (5 s).
- Sliding window on the marker time (`--window`, also in the sidebar), memory capped at 512 MB.
- A status line is refreshed every `--refresh` s without blocking the widgets; the page
  is recomputed only when a new batch arrived. Only the views selected in the sidebar
  are computed.
- The window restarts when the file shrinks or is replaced, or when a new v3.1 JSON
  header follows data rows (gNB restart).
- A large existing file is read from its last 64 MB (headers from its top).

## Offline diagnosis

```bash
python3 tools/csi_diag.py csi_per_rb.csv --out diag [--window t0:t1] [--min-occasions 50]
```

Per SRS occasion: level, tilt (dB/100 RB), ripple, group delay; per UE/antenna/port:
medians, power delay profile, correlations of the dB profiles between UEs, tilt vs
level and time. Writes `diag/summary.json`, `diag/occasions.csv.gz`,
`diag/batch_profiles.npz`, `diag/diag.png` (and `window.png`). `subcarrier` files are
first reduced to RBs (complex mean of the logged subcarriers of each RB).

## Tests

```bash
cd v3-flexible/test && ./run_tests.sh      # needs gcc, json-c-devel/libjson-c-dev, python3
```

- `test_layout`: SRS buffer with the OAI layout and RB-coded values; every logged
  row must carry the value of its RB/antenna/port (ASan/UBSan).
- `test_oai_copy`: buffer built with the verbatim OAI w37/w38 copy code, non-zero
  `bwp_start` and comb offset.
- `test_latency`: worst logger call duration while the flush thread writes
  (aw2s-like by default; Benetel-like 100 MHz 4T4R with
  `-DNRB=273 -DNANT=4 -DFFT=4096`).

## Changelog

- **visualizer v9.0** (2026-11-14) — Eight tabs (see Visualizer) instead of fifteen, with
  explanations for students; automatic key findings, grouped per type for many UEs; SRS
  health (missed occasions, pauses, presence); UE comparison, channel (PDP, coherence
  bandwidth and time) and timing/residual-phase analyses; clock-time axes; one heatmap colour
  scale; never-sounded RBs excluded; parser bounds a batch to one flush period. Upload and
  live modes unchanged otherwise.

- **v3.1.1** (2026-10-14) — Same CSV format (3.1). The flush thread swaps buffers with
  the ring instead of copying the rows under the mutex shared with L1: the v3.1 copy
  was O(rows) and blocked the L1 thread up to 43 ms at Benetel scale (4 antennas x
  273 RB, `test_latency`), 0.3 ms at aw2s scale. Priority-inheritance mutex; warning
  when the flush thread cannot be pinned. Images for the 7.2 fronthaul (Benetel RUs).

- **visualizer v8.8** — Live mode (`--live PATH`); upload mode unchanged from v8.7.
  2026-10-05: `subcarrier` granularity (RB / subcarrier resolution), v3.1 detected by
  `format_version` (OCUDU files), `boxplot(tick_labels=)` (matplotlib >= 3.9, `labels=`
  was removed in 3.11); `tools/csi_diag.py` added.

- **v3.1** — Offset-corrected RB index (`first_carrier_offset` passed by the call
  site); multi-symbol SRS; all SRS ports (`N_ap`, was `1 << N_ap`); `all` antennas =
  antennas of the SRS buffer; header written once, always with `ant_rx,port_tx`,
  `sc` column declared; JSON geometry/format fields; UTC markers; CSV written
  outside the mutex shared with L1 (was ~30 ms of L1 blocking every 5 s); ring
  overflow counted; call-site prototype (the v3 anchor never matched, leaving an
  implicit declaration).
- **v3** — Flexible granularity / antenna / port selection, JSON metadata, flush
  thread. Older v1/v2 implementations (CSI-RS/SRS, `src/` at the repository root)
  were removed; they remain in the git history.
