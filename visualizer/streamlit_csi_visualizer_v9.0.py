#!/usr/bin/env python3
"""
CSI Visualizer v9.0 - VECTORIZED & ADAPTIVE
v9.0 (2026-11-14): eight tabs in the order of an analysis instead of eighteen, with an explanation, formulas and
      typical cases in each, written for students: Start here (automatic key findings, data health, guide and
      glossary), UEs, Frequency, Heatmap, Time, Channel, Timing & phase, Antennas/ports/slots. Removed views were
      redundant (several plots of the same per-RB statistics, boxplot/KDE next to histogram/CDF) or misleading
      (raw phase, which rotates between SRS occasions; global IQR outliers that flagged channel dips). Timing and
      channel computations support the subcarrier axis (sample spacing taken from the data). Heatmaps: one panel
      per UE. All UEs selected by default.
      Generic: any number of UEs (distinct colours, grouped findings, one colour scale for all heatmap panels), one
      file per RAN node (gNB or DU), section or full-run files. SRS health per UE from the slots (missed occasions)
      and from the time (pauses, presence), statistical findings only for UEs with enough occasions. Time axes in
      clock time of the CSI markers at round times, to map the curves to the experiment afterwards.
      Parser: a batch covers at most one flush period (the logger writes no marker for an empty flush), so a pause
      in the logging is no longer spread over the next batch.
v8.9 (2026-11-14): SRS occasions taken in file order (frame numbers wrap every 10.24 s); three views:
      "UE Comparison" (all UEs: level in dB over time, frequency response, timing, level CDF + per-UE table),
      "Channel" (power delay profile, frequency correlation / coherence bandwidth, temporal correlation,
      SRS interval integrity), "Phase & Timing" (delay from the phase slope across RBs, residual phase after
      removing that slope and the common phase of each occasion: the raw phase rotates from one occasion to the
      next and its per-RB spread is ~ that of a uniform phase). Never-sounded RBs (all zero, e.g. RB 132 of a
      133-PRB BWP with a 132-RB SRS) excluded from every view by default. Heatmaps: nearest-neighbour cells (no
      smoothing across time bins), optional dB scale, experiment windows (csi_windows.json) drawn on time views.
v8.8 (2026-10-05): "subcarrier" granularity of logger v3.1 (declared 9-column layout with "sc"): RB / subcarrier
      frequency resolution in the sidebar (RB = complex mean of the logged subcarriers of the RB, subcarrier axis =
      12*rb + sc); CSI_SUBCARRIER_SAMPLING and OCUDU pilot-only files (every comb-th subcarrier) leave gaps; v3.1
      detected by "format_version" (OCUDU files have no first_carrier_offset).
      boxplot(labels=) -> tick_labels= (labels removed in matplotlib 3.11; tick_labels needs >= 3.9).
v8.8 (2026-11-05): matplotlib rendering serialized by one process-wide lock (pyplot state and the mathtext parser,
      used for tick labels such as "$\\mathdefault{10^{-10}}$", are not thread-safe: concurrent Streamlit runs -
      live refresh, several tabs - raised ParseException); figures closed after display. UTC markers (logger v3.1)
      are shown in local time: --tz IANA name, default the timezone of the host running Streamlit.
v8.8: live mode: follows a CSV being appended (e.g. the copy made by 5g_ansible playbooks/csi_live.yml),
      sliding window of complete flush batches, auto-refresh, selectable views; upload mode unchanged.
      streamlit run streamlit_csi_visualizer_v9.0.py -- --live /path/csi_per_rb.csv [--window 120] [--refresh 10]
v8.7: reads CSI logger v3.1 files (JSON "columns", offset-corrected RBs, UTC markers); v8.6 notes below
v8.6 changes (validated on rfsim-9 and a 54M-row aw2s capture):
- Timestamps: a "# TIMESTAMP" marker is written by the logger at FLUSH time, i.e. at the END of the
  acquisition window of the rows that follow it -> rows after marker k are placed in (t[k-1], t[k]]
- Marker times are the gNB pod wall clock (not necessarily UTC) -> axis labelled "gNB local time"
- Optional guard-band correction (FFT size + carrier N_RB): the v3 logger indexes the DC-centred SRS
  buffer without the (FFT/2 - 6*N_RB) subcarrier offset
- Cache keyed on file bytes (no more cache clear on every rerun)
- Refuse subcarrier-granularity / inconsistent-column files instead of misparsing them
- Vectorized parser (pandas C engine + first-byte classification), validated == v7.3
- Heatmaps aggregated in TIME BINS (RB x window) -> monotonic time axis, O(N)
- All per-group stats via bincount/groupby (no O(groups x N) masking)
- Variance plots replaced by STANDARD DEVIATION (same units as magnitude)
- Data-driven dimensions (n_rb, n_ant, n_port, n_bins); multi-antenna ready
- Zeros KEPT in magnitude stats (leading all-zero RBs = guard band, see guard-band correction); empty time-bins -> NaN
"""

import streamlit as st

import pandas as pd
import numpy as np
import json, io, calendar, os, re, sys, time, argparse, threading
from collections import deque
from datetime import datetime
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.ticker
from scipy.stats import gaussian_kde, mannwhitneyu
import warnings
warnings.filterwarnings('ignore')

st.set_page_config(page_title="CSI Visualizer v9.0", page_icon="📊", layout="wide", initial_sidebar_state="expanded")

# Units (CSI complex channel estimate, linear arbitrary units from raw I/Q)
U_MAG = "Magnitude |H| (a.u.)"
U_STD = "Std Dev (a.u.)"
FREQ_LABEL = 'RB index'      # 'Subcarrier index (12·rb + sc)' in subcarrier resolution
FREQ_SC = False              # subcarrier resolution selected (heatmaps drop the frequency rows without data)
SC_ROWS_WARN = 20_000_000    # subcarrier files: up to 12x the rows of an RB file
_RNG = np.random.default_rng(0)
RENDER_CAP = 40000   # max scatter points actually drawn

def _sub(n, cap=RENDER_CAP):
    """Index/slice that caps the number of rendered points (rendering only, not stats)."""
    if n <= cap:
        return np.arange(n)
    return _RNG.choice(n, cap, replace=False)

# ===================== DUAL-AXIS HELPER (fixed: real data range, not padded xlim) =====================
def add_time_axis(ax, timestamps_unix):
    if timestamps_unix is None or len(timestamps_unix) == 0:
        return
    t0 = float(np.nanmin(timestamps_unix))
    t_max = float(np.nanmax(timestamps_unix)) - t0
    ax2 = ax.twiny()
    ax2.set_xlim(ax.get_xlim())                 # align with bottom axis coordinates
    xt = np.linspace(0, t_max, 7)               # ticks span ONLY the real data range
    ax2.set_xticks(xt)
    ax2.set_xticklabels([_fmt_marker(t0 + x) for x in xt],
                        rotation=45, ha='left', fontsize=9)
    ax2.set_xlabel(TIME_LABEL, fontsize=10, fontweight='bold')

# ===================== NUMEROLOGY =====================
class Numerology:
    SCS_MAP = {0: 15, 1: 30, 2: 60, 3: 120}
    SLOT_DURATION_MAP = {0: 1.0, 1: 0.5, 2: 0.25, 3: 0.125}
    def __init__(self, scs_mu=1):
        self.scs_mu = scs_mu
        self.scs_khz = self.SCS_MAP[scs_mu]

# ===================== VECTORIZED PARSER (validated equivalent to v7.3) =====================
# Logger flush period (s): csi_flush_thread_func() sleeps 5 s between flushes
FLUSH_PERIOD_S = 5.0
TIME_LABEL = 'gNB local time'   # set after parsing: local time for UTC markers (logger v3.1)
MARKERS_UTC = False              # True after parsing a logger v3.1 file (UTC markers)
DISPLAY_TZ = None                # --tz (zoneinfo); None = timezone of the host running Streamlit

def _fmt_marker(t, utc=None):
    """HH:MM:SS of a marker epoch: UTC markers in the display timezone, older markers as written (pod clock)."""
    if not (MARKERS_UTC if utc is None else utc):
        return datetime.utcfromtimestamp(t).strftime('%H:%M:%S')   # timegm of the naive pod-clock string
    return (datetime.fromtimestamp(t, DISPLAY_TZ) if DISPLAY_TZ else datetime.fromtimestamp(t)).strftime('%H:%M:%S')

def _tz_name(t):
    return datetime.fromtimestamp(t, DISPLAY_TZ).tzname() if DISPLAY_TZ else time.strftime('%Z', time.localtime(t))

def _parse_csi(content: bytes, verbose=True):
    # Takes raw bytes (not the UploadedFile): Streamlit hashes UploadedFile with its read position,
    # which read() changes -> unreliable cache key.
    buf = np.frombuffer(content, dtype=np.uint8)
    nl = np.flatnonzero(buf == 10)
    starts = np.empty(len(nl) + 1, dtype=np.int64); starts[0] = 0; starts[1:] = nl + 1
    ends = np.empty_like(starts); ends[:len(nl)] = nl; ends[len(nl):] = len(buf)
    valid = starts < len(buf)
    first = np.zeros(len(starts), dtype=np.uint8); first[valid] = buf[starts[valid]]
    is_data    = (first >= 48) & (first <= 57)      # data rows start with the frame digit
    is_comment = first == 35                         # '#'
    is_header  = first == 102                         # repeated 'frame,' headers
    data_line_idx = np.flatnonzero(is_data)
    if len(data_line_idx) == 0:
        st.error("❌ No data lines found!"); return None

    # timestamp markers + metadata (slice only the sparse comment lines; no global split)
    metadata = {'granularity': 'rb'}
    marker_lines, marker_ts = [], []
    for i in np.flatnonzero(is_comment):
        l = content[starts[i]:ends[i]]
        if l[:12] == b'# TIMESTAMP:':
            try:
                dt = datetime.strptime(l[12:].strip().decode(), "%Y-%m-%d %H:%M:%S")
                marker_lines.append(int(i)); marker_ts.append(calendar.timegm(dt.timetuple()))
            except Exception:
                pass
        elif l[:3] == b'# {':
            try: metadata.update(json.loads(l[2:].decode()))
            except Exception: pass
    marker_lines = np.array(marker_lines, dtype=np.int64)
    marker_ts = np.array(marker_ts, dtype=np.float64)

    # format detection
    j = int(data_line_idx[0])
    ncols = len(content[starts[j]:ends[j]].decode().strip().split(','))
    is_6col = (ncols == 6)
    gran = metadata.get('granularity', 'rb')
    per_sc = (gran == 'subcarrier')
    if gran not in ('rb', 'subcarrier'):
        st.error(f"❌ granularity='{gran}' is not supported ('rb' or 'subcarrier')"); return None
    # Guard: the v3 logger (before v3.1) adds a subcarrier column in 'subcarrier' granularity without declaring
    # it in the header, so the layout cannot be trusted -> only accept subcarrier files with a declared column list.
    if per_sc and 'columns' not in metadata:
        st.error("❌ granularity='subcarrier' without a JSON \"columns\" list (logger before v3.1): "
                 "column layout cannot be trusted"); return None
    if 'columns' in metadata:  # logger v3.1: explicit column list
        layouts = ([["frame","slot","rnti","ant_rx","port_tx","rb","sc","real","imag"]] if per_sc else
                   [["frame","slot","rnti","rb","real","imag"], ["frame","slot","rnti","ant_rx","port_tx","rb","real","imag"]])
        if list(metadata['columns']) not in layouts:
            st.error(f"❌ Unsupported column layout for granularity '{gran}': {metadata['columns']}"); return None
        if ncols != len(metadata['columns']):
            st.error(f"❌ {ncols} columns found, {len(metadata['columns'])} declared in the JSON metadata"); return None
    elif 'nb_antenna_rx' in metadata and 'nb_ports_tx' in metadata:
        exp_cols = 8 if (metadata['nb_antenna_rx'] > 1 or metadata['nb_ports_tx'] > 1) else 6
        if ncols != exp_cols:
            st.error(f"❌ {ncols} columns found, {exp_cols} expected from the JSON metadata"); return None
    elif ncols not in (6, 8):
        st.error(f"❌ Unexpected column count: {ncols}"); return None
    names = (["frame","slot","rnti","rb","real","imag"] if is_6col
             else ["frame","slot","rnti","ant","port","rb","sc","real","imag"] if per_sc
             else ["frame","slot","rnti","ant","port","rb","real","imag"])
    dtypes = {"frame":np.int32,"slot":np.int16,"rb":np.int16,"real":np.float32,
              "imag":np.float32,"rnti":str,"ant":np.int8,"port":np.int8,"sc":np.int16}
    if verbose: st.success(f"✅ Detected format: {'6-col (1 ant/port)' if is_6col else '9-col (subcarrier, multi ant/port)' if per_sc else '8-col (multi ant/port)'}")

    df = pd.read_csv(io.BytesIO(content), header=None, names=names, comment="#",
                     skiprows=is_header.nonzero()[0].tolist(),
                     dtype=dtypes, engine="c", skip_blank_lines=True)
    if len(df) != len(data_line_idx):
        st.warning(f"⚠️ Row count {len(df)} != classified {len(data_line_idx)} (continuing)")

    frames = df["frame"].to_numpy()
    slots  = df["slot"].to_numpy()
    rbs    = df["rb"].to_numpy()
    scs    = df["sc"].to_numpy() if per_sc else None
    if per_sc and len(scs) and (int(scs.min()) < 0 or int(scs.max()) > 11):
        st.error(f"❌ sc outside 0..11 (min {int(scs.min())}, max {int(scs.max())})"); return None
    reals  = df["real"].to_numpy()
    imags  = df["imag"].to_numpy()
    n = len(df)
    if is_6col:
        ants = np.zeros(n, np.int8); ports = np.zeros(n, np.int8)
    else:
        ants = df["ant"].to_numpy(); ports = df["port"].to_numpy()

    cat = df["rnti"].astype("category"); codes = cat.cat.codes.to_numpy()
    cmap = np.array([int(c.replace("0x",""),16) if "0x" in str(c) else int(c)
                     for c in cat.cat.categories], dtype=np.int32)
    rbtis = cmap[codes]

    L = data_line_idx[:n]
    if len(marker_lines) >= 1:
        # The logger writes "# TIMESTAMP: t_k" when it flushes, then the rows buffered since the previous
        # flush. Rows after marker k were therefore acquired in (t_{k-1}, t_k]; for the first batch the
        # window start is t_0 - FLUSH_PERIOD_S. Rows are spread linearly inside their window.
        # The flush thread runs every FLUSH_PERIOD_S and writes nothing when no row was logged (UEs gone, no
        # SRS): after such a pause the next batch still covers only the last flush period, not the whole pause
        # (v9.0: window start = max(t_{k-1}, t_k - FLUSH_PERIOD_S); before, the pause was spread over the batch).
        k = np.clip(np.searchsorted(marker_lines, L, "right") - 1, 0, len(marker_lines)-1)
        t_end = marker_ts[k]
        prev_ts = np.concatenate([[marker_ts[0] - FLUSH_PERIOD_S], marker_ts[:-1]])
        prev_ts = np.maximum(prev_ts, np.asarray(marker_ts, dtype=np.float64) - FLUSH_PERIOD_S)
        t_start = prev_ts[k]
        _, first_pos, cnt = np.unique(k, return_index=True, return_counts=True)
        kk = np.unique(k)
        first_L = np.zeros(len(marker_lines), np.int64); last_L = np.zeros(len(marker_lines), np.int64)
        first_L[kk] = L[first_pos]; last_L[kk] = L[first_pos + cnt - 1]
        span = np.maximum(last_L[k] - first_L[k], 1)
        timestamps = t_start + (L - first_L[k]).astype(np.float64) / span * (t_end - t_start)
        if verbose: st.success(f"✅ Batch-window interpolation: {n:,} records, {len(marker_lines)} markers "
                   f"({marker_ts[-1]-marker_ts[0]+FLUSH_PERIOD_S:.1f}s)")
    else:
        timestamps = np.arange(n, dtype=np.float64)
        st.warning("⚠️ No timestamps - sequential numbering")

    cols = {'frames': frames, 'slots': slots, 'rbtis': rbtis, 'ants': ants, 'ports': ports,
            'timestamps': timestamps}
    if not per_sc:
        return _build_view(cols, rbs, reals, imags, metadata)
    # Subcarrier file: two views. RB view = complex mean of the logged subcarriers of each RB of each
    # (occasion, antenna, port); the logger writes the subcarriers of an RB on consecutive rows.
    n_sc_rows = n
    new = np.ones(n, dtype=bool)
    if n > 1:
        new[1:] = ((rbs[1:] != rbs[:-1]) | (frames[1:] != frames[:-1]) | (slots[1:] != slots[:-1]) |
                   (rbtis[1:] != rbtis[:-1]) | (ants[1:] != ants[:-1]) | (ports[1:] != ports[:-1]))
    first = np.flatnonzero(new)
    cnt = np.diff(np.append(first, n)).astype(np.float64)
    rb_re = (np.add.reduceat(reals.astype(np.float64), first) / cnt).astype(np.float32)
    rb_im = (np.add.reduceat(imags.astype(np.float64), first) / cnt).astype(np.float32)
    rb_view = _build_view({k: v[first] for k, v in cols.items()}, rbs[first], rb_re, rb_im, metadata)
    f_idx = (rbs.astype(np.int32) * 12 + scs).astype(np.int32)     # subcarrier axis: 12*rb + sc
    sc_view = _build_view(cols, f_idx, reals, imags, metadata)
    for v in (rb_view, sc_view):
        v['stats']['sc_rows'] = n_sc_rows
        v['stats']['sc_list'] = sorted(np.unique(scs).tolist())
    rb_view['sc_view'] = sc_view
    return rb_view

def _build_view(cols, rbs, reals, imags, metadata):
    """Magnitude / phase / stats of one frequency resolution (rbs = RB index, or 12*rb + sc)."""
    n = len(rbs)
    frames, slots, rbtis = cols['frames'], cols['slots'], cols['rbtis']
    ants, ports, timestamps = cols['ants'], cols['ports'], cols['timestamps']
    mags = np.sqrt(reals*reals + imags*imags).astype(np.float32)
    phases = np.arctan2(imags, reals).astype(np.float32)

    duration = float(timestamps.max() - timestamps.min()) if n > 1 else float(n)
    stats = {
        'total_records': n, 'num_ues': int(len(np.unique(rbtis))),
        'mag_mean': float(mags.mean()), 'mag_std': float(mags.std()),
        'mag_min': float(mags.min()), 'mag_max': float(mags.max()),
        'mag_median': float(np.median(mags)),
        'rnti_list': sorted(np.unique(rbtis).tolist()),
        'ant_list': sorted(np.unique(ants).tolist()),
        'port_list': sorted(np.unique(ports).tolist()),
        'slot_list': sorted(np.unique(slots).tolist()),
        'duration': duration,
    }
    return {'mags': mags, 'phases': phases, 'timestamps': timestamps, 'rbtis': rbtis,
            'ants': ants, 'ports': ports, 'rbs': rbs, 'frames': frames, 'slots': slots,
            'stats': stats, 'metadata': metadata}

# Upload mode: cached on the file bytes. Live mode calls _parse_csi directly (new bytes at every refresh).
parse_csi_streaming = st.cache_data(_parse_csi)

# ===================== LIVE MODE =====================
LIVE_INITIAL_BYTES = 64 << 20    # first open of a large file: start this far from its end
LIVE_MAX_READ = 256 << 20        # max bytes read per poll
LIVE_MAX_BYTES = 512 << 20       # memory cap of the sliding window
_NON_ROW = re.compile(rb"^(?:[^0-9\n][^\n]*)?\n", re.M)   # any line that is not a data row

class LiveTail:
    """Follows a CSV that is being appended and keeps the complete flush batches (marker + rows)
    of the last window_s seconds (marker time). A batch is complete when the next marker arrives,
    so the view lags by up to one flush period. Restarts from scratch when the file shrinks or is
    replaced (streamer reconnection, size cap) or when a new v3.1 JSON header follows data rows
    (gNB restart: the logger truncates the file and writes the header again)."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.resets = 0
        self.dropped = 0
        self._reset()

    def _reset(self):
        self.offset, self.ino, self.carry = 0, None, b""
        self.json_hdr = self.col_hdr = None
        self._clear_data()

    def _clear_data(self):
        self.batches = deque()      # (t_marker, marker_line, rows_bytes), complete batches
        self.nbytes = 0
        self.cur = None             # [t_marker, marker_line, [row segments]] batch being received
        self.rows_seen = False

    def _close_batch(self):
        if self.cur is not None and self.cur[2]:
            if not self.batches or self.cur[0] >= self.batches[-1][0]:
                rows = b"".join(self.cur[2])
                self.batches.append((self.cur[0], self.cur[1], rows))
                self.nbytes += len(rows)
        self.cur = None

    def _line(self, line, header_only=False):
        if line.startswith(b"# {"):
            if self.json_hdr is None:
                self.json_hdr = line
            elif self.rows_seen and (b'"format_version"' in self.json_hdr or line != self.json_hdr):
                # v3.1 writes its header once: a new one after data rows = gNB restart
                keep = self.cur if (self.cur is not None and not self.cur[2]) else None
                self._clear_data()
                self.json_hdr, self.col_hdr, self.cur = line, None, keep
                self.resets += 1
        elif line.startswith(b"frame"):
            if self.col_hdr is None:
                self.col_hdr = line
        elif header_only:
            return
        elif line.startswith(b"# TIMESTAMP:"):
            self._close_batch()
            try:
                t = calendar.timegm(datetime.strptime(line[12:].strip().decode(), "%Y-%m-%d %H:%M:%S").timetuple())
                self.cur = [t, line, []]
            except Exception:
                self.cur = None
        elif line.startswith(b"# DROPPED:"):
            try:
                self.dropped += int(line.split(b":", 1)[1])
            except ValueError:
                pass

    def _feed(self, block):
        pos = 0
        for m in _NON_ROW.finditer(block):
            if m.start() > pos and self.cur is not None:
                self.cur[2].append(block[pos:m.start()]); self.rows_seen = True
            self._line(m.group(0))
            pos = m.end()
        if pos < len(block) and self.cur is not None:
            self.cur[2].append(block[pos:]); self.rows_seen = True

    def poll(self, window_s):
        """Read what was appended since the last poll. False if the file does not exist."""
        with self.lock:
            try:
                st_ = os.stat(self.path)
            except OSError:
                return False
            if self.ino is not None and (st_.st_ino != self.ino or st_.st_size < self.offset):
                self._reset(); self.resets += 1
            if self.ino is None:
                self.ino = st_.st_ino
                if st_.st_size > LIVE_INITIAL_BYTES:
                    # large file: headers from its top, data from its end (rows before the first
                    # marker read are ignored, so starting mid-line is harmless)
                    with open(self.path, "rb") as f:
                        head = f.read(1 << 20)
                    for l in head.split(b"\n")[:-1]:
                        self._line(l + b"\n", header_only=True)
                    self.offset = st_.st_size - LIVE_INITIAL_BYTES
            n = min(st_.st_size - self.offset, LIVE_MAX_READ)
            if n > 0:
                with open(self.path, "rb") as f:
                    f.seek(self.offset); buf = f.read(n)
                self.offset += len(buf)
                data = self.carry + buf
                cut = data.rfind(b"\n") + 1
                self.carry = data[cut:]
                self._feed(data[:cut])
            if self.batches:
                t_last = self.batches[-1][0]
                while self.batches and (self.batches[0][0] <= t_last - window_s or self.nbytes > LIVE_MAX_BYTES):
                    self.nbytes -= len(self.batches.popleft()[2])
            self.mtime = st_.st_mtime
            return True

    def key(self):
        with self.lock:
            return (self.resets, len(self.batches), self.batches[-1][0] if self.batches else None)

    def snapshot(self):
        """Bytes of a valid CSV (JSON header, column line, complete batches) + info."""
        with self.lock:
            parts = [h for h in (self.json_hdr, self.col_hdr) if h]
            for _, marker, rows in self.batches:
                parts.append(marker); parts.append(rows)
            info = {"batches": len(self.batches), "bytes": self.nbytes, "resets": self.resets,
                    "dropped": self.dropped,
                    "t_first": self.batches[0][0] if self.batches else None,
                    "t_last": self.batches[-1][0] if self.batches else None}
            return b"".join(parts), info

@st.cache_resource
def _live_tail(path):
    return LiveTail(path)

@st.cache_resource
def _mpl_lock():
    # One lock per process (cache_resource), not per script run: pyplot state and the mathtext parser are
    # shared by the threads Streamlit uses for concurrent runs (sessions, live fragment reruns).
    return threading.Lock()

def show_fig(make, *args, **kwargs):
    """Build, display and close a figure while holding the matplotlib lock."""
    with _mpl_lock():
        fig = make(*args, **kwargs)
        try:
            st.pyplot(fig, width='stretch')
        finally:
            plt.close(fig)

def _cli_args():
    # streamlit run streamlit_csi_visualizer_v9.0.py -- --live PATH --window S --refresh S
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--live", default="")
    ap.add_argument("--window", type=int, default=120)
    ap.add_argument("--refresh", type=int, default=10)
    ap.add_argument("--tz", default="", help="IANA timezone for UTC markers (default: host timezone)")
    return ap.parse_known_args(sys.argv[1:])[0]

def detect_gaps(timestamps, threshold_s=1.0):
    valid = ~np.isnan(timestamps)
    if valid.sum() < 2:
        return []
    ts = np.sort(timestamps[valid])
    d = np.diff(ts)
    idx = np.flatnonzero(d > threshold_s)
    return [{'ts_start': float(ts[i]), 'ts_end': float(ts[i+1]), 'duration_s': float(d[i])} for i in idx]

# ===================== VECTORIZED GROUP-STAT HELPERS =====================
def _grp_stats(values, keys, n_keys):
    """mean, std(ddof=0), count per integer key in [0, n_keys). Empty -> NaN. One pass, O(N)."""
    keys = keys.astype(np.int64)
    cnt = np.bincount(keys, minlength=n_keys)[:n_keys].astype(np.float64)
    s   = np.bincount(keys, weights=values,        minlength=n_keys)[:n_keys]
    s2  = np.bincount(keys, weights=values*values, minlength=n_keys)[:n_keys]
    with np.errstate(invalid='ignore', divide='ignore'):
        mean = s / cnt
        var = np.maximum(s2 / cnt - mean*mean, 0.0)
        std = np.sqrt(var)
    mean[cnt == 0] = np.nan; std[cnt == 0] = np.nan
    return mean, std, cnt

def _timebin_grid(values, rbs, tsec, window, n_rb, n_bins):
    """Mean over (rb, time-bin) cells (averages across antennas+frames in the bin). NaN if empty."""
    bin_idx = np.clip((tsec / window).astype(np.int64), 0, n_bins - 1)
    flat = rbs.astype(np.int64) * n_bins + bin_idx
    minlen = n_rb * n_bins
    s = np.bincount(flat, weights=values, minlength=minlen)[:minlen]
    c = np.bincount(flat,                 minlength=minlen)[:minlen]
    with np.errstate(invalid='ignore', divide='ignore'):
        g = s / c
    g[c == 0] = np.nan
    return g.reshape(n_rb, n_bins)

def _compact_freq(grid, axis):
    """Subcarrier resolution with subcarrier_sampling or SRS comb: most frequency indices hold no data, and the
    empty rows wash out the image when it is downsampled for display. Keeps only the frequency indices with data
    (image index i <-> frequency index idx[i]) when they are less than half of the axis; else returns idx None."""
    other = 1 - axis
    idx = np.flatnonzero(~np.all(np.isnan(grid), axis=other))
    if FREQ_SC and len(idx) > 1 and len(idx) <= grid.shape[axis] // 2:
        return np.take(grid, idx, axis=axis), idx
    return grid, None

def _freq_ticks(set_ticks, set_labels, idx):
    """Ticks of a compacted frequency axis, labelled with the real frequency indices."""
    pos = np.unique(np.linspace(0, len(idx) - 1, 7).round().astype(int))
    set_ticks(pos); set_labels([str(int(idx[p])) for p in pos])

# ===================== HEATMAP =====================
def _heatmap_facets(groups, values, rbs, tsec, t0, window, n_rb, n_bins, cmap, cbar_label, title_base,
                    to_db=False, windows=None):
    n = len(groups)
    fig, axs = plt.subplots(n, 1, figsize=(15, max(5, (4.2 if n <= 3 else 2.6) * n)), squeeze=False)
    axs = axs[:, 0]
    grids = []
    for label, mask in groups:
        grid = _timebin_grid(values[mask], rbs[mask], tsec[mask], window, n_rb, n_bins)
        if to_db:                                  # dB of the cell mean (empty or all-zero cells -> NaN)
            with np.errstate(invalid='ignore', divide='ignore'):
                grid = np.where(grid > 0, 20 * np.log10(grid), np.nan)
        grids.append(_compact_freq(grid, 0))
    # one colour scale for every panel (1st-99th percentile of all cells): the same colour is the same level in
    # every panel, so UEs / antennas can be compared directly
    allv = np.concatenate([g[np.isfinite(g)] for g, _ in grids] or [np.array([0.0])])
    vmin, vmax = (np.percentile(allv, [1, 99]) if len(allv) else (None, None))
    for k, ((label, mask), (grid, idx)) in enumerate(zip(groups, grids)):
        y0, y1 = (-0.5, len(idx) - 0.5) if idx is not None else (0, n_rb)
        # nearest: one flat colour per (RB, time-bin) cell; the default resampling smoothed steps across bins
        im = axs[k].imshow(grid, aspect='auto', cmap=cmap, origin='lower', extent=[0, n_bins*window, y0, y1],
                           interpolation='nearest', vmin=vmin, vmax=vmax)
        for name, ws, we in (windows or []):
            for x in (ws - t0, we - t0):
                if 0 <= x <= n_bins * window:
                    axs[k].axvline(x, color='white', lw=0.8, ls='--')
            if k == 0 and we > t0 and ws < t0 + n_bins * window:
                axs[k].text(max(ws - t0, 0) + 0.2, y1, name, color='white', fontsize=7, va='top', ha='left')
        if idx is not None:
            _freq_ticks(axs[k].set_yticks, axs[k].set_yticklabels, idx)
        axs[k].set_title(title_base + (f' — {label}' if label else ''))
        axs[k].set_ylabel(FREQ_LABEL)
        plt.colorbar(im, ax=axs[k], label=cbar_label + (' (dB)' if to_db else ''))
    for ax in axs:                            # clock time on every panel, to map the map to the experiment
        _clock_axis(ax, t0)
    plt.tight_layout(); return fig

def _heatmap_groups(n, ants, slots, per_antenna, rntis=None):
    # Never average different UEs (different channels), heterogeneous slots (different TX occasions) nor imbalanced
    # antennas (mean is dominated by the strong one and hides anti-correlated per-antenna structure).
    multi_ue = rntis is not None and len(np.unique(rntis)) > 1
    multi_slot = slots is not None and len(np.unique(slots)) > 1
    multi_ant  = ants is not None and len(np.unique(ants)) > 1
    slot_vals = sorted(np.unique(slots).tolist()) if multi_slot else [None]
    ant_vals  = sorted(np.unique(ants).tolist()) if (per_antenna and multi_ant) else [None]
    ue_vals = sorted(np.unique(rntis).tolist()) if multi_ue else [None]
    groups = []
    for u in ue_vals:
        for s in slot_vals:
            for a in ant_vals:
                mask = np.ones(n, dtype=bool); label = []
                if u is not None: mask = mask & (rntis == u); label.append(f'UE 0x{int(u):04x}')
                if s is not None: mask = mask & (slots == s); label.append(f'Slot {s}')
                if a is not None: mask = mask & (ants == a);  label.append(f'Ant {a}')
                if mask.any():                      # e.g. a UE that never uses this slot
                    groups.append((' · '.join(label) if label else None, mask))
    return groups

def plot_heatmap_mag_with_time(mags, rbs, frames, timestamps, ants=None, window=10.0, per_antenna=False, slots=None,
                               to_db=False, windows=None, rntis=None):
    t0 = float(np.nanmin(timestamps)); tsec = timestamps - t0
    n_bins = int(np.floor(float(tsec.max()) / window)) + 1; n_rb = int(rbs.max()) + 1
    groups = _heatmap_groups(len(mags), ants, slots, per_antenna, rntis)
    return _heatmap_facets(groups, mags, rbs, tsec, t0, window, n_rb, n_bins,
                           'viridis', U_MAG, f'Magnitude Heatmap: RB × {int(window)}s-bin', to_db, windows)

# ===================== ANALYSIS CORE: SRS OCCASIONS, TIMING, RESIDUAL PHASE, CHANNEL =====================
# An SRS occasion = the consecutive rows of one (rnti, frame, slot, antenna, port) in file order. Frame numbers
# wrap every 1024 frames (10.24 s), so (frame, slot) alone does NOT identify an occasion over a longer file.
# Frequency axis: RB index (one sample per RB, spacing 12 subcarriers) or subcarrier index 12*rb + sc (spacing 1
# subcarrier, possibly sampled every few subcarriers): freq_unit_hz = Hz per unit of the frequency index.
OCC_CAP = 1500          # max occasions per UE used by the channel analysis (evenly subsampled)
PDP_FFT = 1024          # IFFT size of the power delay profile (zero-padded)
UE_COLORS = plt.rcParams['axes.prop_cycle'].by_key()['color']
MIN_OCC_STATS = 25      # occasions needed before a UE gets statistical findings (≈ 1 s at a 40-ms SRS period)

def ue_palette(rntis):
    """Distinct colours for any number of UEs: tab10 up to 10, tab20 up to 20, then evenly spread hues."""
    n = len(rntis)
    if n <= 10:
        cols = plt.get_cmap('tab10').colors
    elif n <= 20:
        cols = plt.get_cmap('tab20').colors
    else:
        cols = [plt.get_cmap('hsv')(i / n) for i in range(n)]
    return {r: matplotlib.colors.to_hex(cols[i % len(cols)]) for i, r in enumerate(rntis)}

class _ClockLocator(matplotlib.ticker.Locator):
    """Ticks at round clock times (multiples of 1 s ... 1 h of the epoch) for an axis in seconds from t0."""
    STEPS = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200)

    def __init__(self, t0, n=7):
        self.t0, self.n = t0, n

    def __call__(self):
        lo, hi = sorted(self.axis.get_view_interval())
        span = max(hi - lo, 1e-9)
        step = next((s for s in self.STEPS if span / s <= self.n), self.STEPS[-1])
        first = np.ceil((self.t0 + lo) / step) * step
        return np.arange(first, self.t0 + hi + 1e-9, step) - self.t0

def _clock_axis(ax, t0):
    """x axis in seconds from t0, labelled with the clock time of the CSI markers (HH:MM:SS) at round times, to
    map the curves to the experiment afterwards."""
    ax.xaxis.set_major_locator(_ClockLocator(t0))
    ax.xaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda x, _: _fmt_marker(t0 + x)))
    ax.set_xlabel(TIME_LABEL)

def _legend(ax, n):
    """Legend that stays readable with many UEs."""
    if n:
        ax.legend(fontsize=7 if n > 6 else 8, ncol=1 if n <= 6 else (2 if n <= 16 else 3), framealpha=0.7)

def occasion_ids(frames, slots, rbtis, ants, ports):
    """Occasion index (0..n_occ-1) of each row, rows kept in file order."""
    n = len(frames)
    if n == 0:
        return np.zeros(0, np.int64), 0
    new = np.ones(n, dtype=bool)
    new[1:] = ((frames[1:] != frames[:-1]) | (slots[1:] != slots[:-1]) | (rbtis[1:] != rbtis[:-1])
               | (ants[1:] != ants[:-1]) | (ports[1:] != ports[:-1]))
    occ = np.cumsum(new) - 1
    return occ, int(occ[-1]) + 1

def occasion_table(mags, phases, fidx, rbtis, frames, slots, ts, ants, ports, freq_unit_hz):
    """Per-occasion level and timing, and the residual phase of each row.
    step = most frequent spacing of consecutive samples (1 RB, or the subcarrier sampling);
    alpha = angle(sum H[k+step] H[k]*) over neighbouring sounded samples (phase step, no unwrapping);
    delay = -alpha / (2 pi step freq_unit); residual phase = phase after removing that slope and the common phase."""
    occ, n_occ = occasion_ids(frames, slots, rbtis, ants, ports)
    nz = mags > 0
    H = (mags * np.exp(1j * phases)).astype(np.complex64)
    f = fidx.astype(np.int64)
    first = np.flatnonzero(np.r_[True, occ[1:] != occ[:-1]])
    same = occ[1:] == occ[:-1]
    d = f[1:] - f[:-1]
    step = int(pd.Series(d[same & (d > 0)]).mode().iloc[0]) if np.any(same & (d > 0)) else 1
    cnt = np.bincount(occ, weights=nz, minlength=n_occ)
    with np.errstate(invalid='ignore', divide='ignore'):
        mean_mag = np.bincount(occ, weights=mags * nz, minlength=n_occ) / cnt
    adj = same & (d == step) & nz[1:] & nz[:-1]
    prod = H[1:][adj] * np.conj(H[:-1][adj]); o = occ[1:][adj]
    alpha = np.arctan2(np.bincount(o, weights=prod.imag, minlength=n_occ),
                       np.bincount(o, weights=prod.real, minlength=n_occ))
    k = (f - f[first][occ]) / step
    Hd = H * np.exp(-1j * alpha[occ] * k).astype(np.complex64)
    phi0 = np.arctan2(np.bincount(occ, weights=Hd.imag * nz, minlength=n_occ),
                      np.bincount(occ, weights=Hd.real * nz, minlength=n_occ))
    resid = np.angle(Hd * np.exp(-1j * phi0[occ])).astype(np.float32)
    resid[~nz] = np.nan
    zr = np.where(nz, np.exp(1j * np.nan_to_num(resid)), 0)
    with np.errstate(invalid='ignore', divide='ignore'):
        mean_db = 20 * np.log10(mean_mag)
        linearity = np.abs(np.bincount(occ, weights=zr.real, minlength=n_occ)
                           + 1j * np.bincount(occ, weights=zr.imag, minlength=n_occ)) / cnt
    table = pd.DataFrame({'rnti': rbtis[first], 't': ts[first], 'frame': frames[first].astype(np.int64),
                          'slot': slots[first].astype(np.int64), 'ant': ants[first], 'port': ports[first],
                          'n_sounded': cnt, 'mean_mag': mean_mag, 'mean_db': mean_db,
                          'delay_ns': -alpha / (2 * np.pi * step * freq_unit_hz) * 1e9, 'linearity': linearity})
    return occ, table, resid, step

def srs_health(table, slots_per_frame, slot_s):
    """SRS regularity of each UE on its first antenna / port. Frame numbers wrap every 1024 frames (10.24 s), so
    the slot interval is only trusted when the time interval is short; longer pauses are measured with the
    timestamps (absences: UE detached, no SRS, logger idle).
      period  = most frequent slot interval
      missed  = occasions missing inside regular sequences (interval = k x period, k >= 2, time < 1 s)
      absent  = pauses of 1 s or more (count and total duration)
      other   = remaining intervals (rescheduled SRS)"""
    out = {}
    for r, g in table.groupby('rnti'):
        g = g[(g.ant == g.ant.min()) & (g.port == g.port.min())]
        a = g.frame.to_numpy() * slots_per_frame + g.slot.to_numpy()
        d = np.diff(a) % (1024 * slots_per_frame)
        dt = np.diff(g.t.to_numpy())
        short = dt < 1.0
        period = int(pd.Series(d[short]).mode().iloc[0]) if short.any() else 0
        k = np.where(short & (period > 0) & (d % max(period, 1) == 0), d // max(period, 1), 0)
        missed = int(np.sum(np.maximum(k - 1, 0)))
        other = int(np.sum(short & (k == 0)))
        out[r] = {'occasions': len(g), 'period': period, 'period_ms': period * slot_s * 1e3, 'missed': missed,
                  'other': other, 'absences': int(np.sum(~short)), 'absent_s': float(dt[~short].sum()),
                  'first': float(g.t.min()), 'last': float(g.t.max()), 'intervals': d[short]}
    return out

def occasion_matrix(occ, fidx, mags, phases, table, rnti, n_f, resid=None, rows_idx=None):
    """Occasions x frequency-index complex matrix of one UE (first antenna / port), evenly subsampled to OCC_CAP
    occasions. resid given: |H| e^{j residual phase} (slope and common phase removed). Unsounded cells = 0.
    rows_idx: indices of the rows of this UE (avoids a pass over every row of the file per UE)."""
    sel = table.index[(table.rnti == rnti) & (table.ant == table.ant.min()) & (table.port == table.port.min())]
    if len(sel) > OCC_CAP:
        sel = sel[np.linspace(0, len(sel) - 1, OCC_CAP).round().astype(int)]
    pos = np.full(len(table), -1, np.int64); pos[sel] = np.arange(len(sel))
    if rows_idx is not None:
        occ, fidx, mags, phases = occ[rows_idx], fidx[rows_idx], mags[rows_idx], phases[rows_idx]
        resid = None if resid is None else resid[rows_idx]
    rows = pos[occ] >= 0
    M = np.zeros((len(sel), n_f), np.complex64)
    ph = phases[rows] if resid is None else np.nan_to_num(resid[rows])
    M[pos[occ][rows], fidx[rows].astype(np.int64)] = mags[rows] * np.exp(1j * ph)
    return M, table.loc[sel]

def channel_metrics(M, step, freq_unit_hz):
    """Power delay profile, frequency correlation, coherence bandwidth, RMS delay spread, selectivity of one UE,
    from the sounded samples (spacing step x freq_unit_hz)."""
    cols = np.flatnonzero(np.any(M != 0, axis=0))
    if len(cols) < 4 or len(M) == 0:
        return None
    cols = np.arange(cols[0], cols[-1] + 1, step)
    Hs = M[:, cols]
    n = Hs.shape[1]
    df = step * freq_unit_hz
    # Hann window: the rectangular band edges give sinc sidelobes (-13 dB) that would be read as paths and inflate
    # tau_rms; the window widens the main lobe instead (resolution ~1.5 / (n df))
    win = np.hanning(n + 2)[1:-1].astype(np.float32)
    p = np.fft.fftshift(np.mean(np.abs(np.fft.ifft(Hs * win, PDP_FFT, axis=1)) ** 2, axis=0))
    tau_ns = (np.arange(PDP_FFT) - PDP_FFT // 2) / (PDP_FFT * df) * 1e9
    p_db = 10 * np.log10(p / p.max() + 1e-12)
    keep = p_db > -20                                     # taps within 20 dB of the peak (noise floor guard)
    w = p[keep]; t = tau_ns[keep]
    tau_mean = float(np.sum(w * t) / np.sum(w))
    tau_rms = float(np.sqrt(max(np.sum(w * t * t) / np.sum(w) - tau_mean ** 2, 0.0)))
    pw = np.sum(np.abs(Hs) ** 2, axis=1)
    lags = np.arange(0, max(2, n // 2))
    corr = np.array([np.mean(np.abs(np.sum(Hs[:, l:] * np.conj(Hs[:, :n - l]), axis=1)) / pw) for l in lags])
    def bw(level):
        below = np.flatnonzero(corr < level)
        return float(lags[below[0]] * step) if len(below) else None     # in frequency-index units
    resp = np.mean(np.abs(Hs), axis=0)
    resp_db = 20 * np.log10(resp + 1e-9)
    notch = int(cols[np.argmin(resp_db)])
    return {'tau_ns': tau_ns, 'pdp_db': p_db, 'tau_rms_ns': tau_rms, 'lags_f': lags * step, 'corr': corr,
            'bc90': bw(0.9), 'bc50': bw(0.5), 'selectivity_db': float(resp_db.max() - resp_db.min()),
            'notch_f': notch, 'resolution_ns': 1.5 / (n * df) * 1e9}

def temporal_correlation(Mres, dt_s, max_lag_s=10.0):
    """|rho(lag)| between occasions o and o+lag of the residual-phase CSI (timing drift and common phase removed,
    so they do not count as decorrelation)."""
    n = len(Mres)
    if n < 3 or dt_s <= 0:
        return np.array([]), np.array([])
    pw = np.sum(np.abs(Mres) ** 2, axis=1)
    max_lag = int(min(n - 1, max(1, round(max_lag_s / dt_s))))
    lags = np.unique(np.linspace(1, max_lag, min(max_lag, 60)).round().astype(int))
    with np.errstate(invalid='ignore', divide='ignore'):
        rho = [np.nanmean(np.abs(np.sum(Mres[l:] * np.conj(Mres[:-l]), axis=1)) / np.sqrt(pw[l:] * pw[:-l]))
               for l in lags]
    return lags * dt_s, np.array(rho)

def per_freq_stats(mags_db, fidx, n_f, occ_level):
    """Per frequency index: mean, p10, p90, min, max (dB), and the RB-specific temporal variability: CV over time of
    |H| divided by the mean level of its occasion (occ_level, linear), so that level changes common to the whole
    band (power, gain) do not count. Sounded rows only."""
    df = pd.DataFrame({'f': fidx.astype(np.int64), 'db': mags_db})
    g = df.groupby('f')['db']
    # quantiles from an even subsample (at most ~2000 values per RB): exact enough, and O(N) on full-run files
    stride = max(1, len(df) // (2000 * max(df.f.nunique(), 1)))
    q = df.iloc[::stride].groupby('f')['db'].quantile([0.1, 0.9]).unstack()
    out = pd.DataFrame({'mean': g.mean(), 'p10': q[0.1], 'p90': q[0.9], 'min': g.min(), 'max': g.max()})
    rel = pd.Series(10 ** (df.db.to_numpy() / 20) / occ_level).groupby(df.f.to_numpy())
    out['cv'] = rel.std(ddof=0) / rel.mean()
    return out.reindex(range(n_f))

def _shade_windows(ax, windows, t0, label=True):
    """Experiment windows (csi_windows.json): shaded spans with their name, x axis in s from t0."""
    for i, (name, s, e) in enumerate(windows or []):
        ax.axvspan(s - t0, e - t0, color='0.85' if i % 2 else '0.93', zorder=0, lw=0)
        if label:
            ax.text((s + e) / 2 - t0, 1.0 + 0.035 * (i % 2), name, transform=ax.get_xaxis_transform(), ha='center',
                    va='bottom', fontsize=7, clip_on=False)

def _per_second(t, v):
    """1-s median (robust trend) of an occasion series; seconds without data are NaN, so lines break during a
    pause instead of joining across it."""
    s = pd.Series(v).groupby(np.floor(t)).median()
    if len(s) > 1:
        s = s.reindex(np.arange(s.index.min(), s.index.max() + 1))
    return s.index.to_numpy(), s.to_numpy()

def ue_label(r):
    return f"0x{int(r):04x}"

def _ue_items(d):
    """(colour, rnti, value) for each UE, colours stable across views (sorted RNTI)."""
    return [(UE_COLORS[i % len(UE_COLORS)], r, d[r]) for i, r in enumerate(sorted(d))]

# ===================== VIEWS =====================
def plot_ues(table, resp, windows, t0, colors):
    """UEs: level over time (per occasion + 1-s median), frequency response, level CDF."""
    fig = plt.figure(figsize=(15, 10))
    gs = fig.add_gridspec(2, 2, height_ratios=[1, 1])
    a_t = fig.add_subplot(gs[0, :]); a_f = fig.add_subplot(gs[1, 0]); a_c = fig.add_subplot(gs[1, 1])
    for r, g in table.groupby('rnti'):
        c = colors.get(r); t = g.t.to_numpy() - t0
        a_t.plot(t, g.mean_db, '.', ms=2, alpha=0.25, color=c)
        x, y = _per_second(t, g.mean_db.to_numpy()); a_t.plot(x, y, '-', lw=1.6, color=c, label=ue_label(r))
        if r in resp:
            a_f.plot(resp[r][0], resp[r][1], '-', lw=1.6, color=c, label=ue_label(r))
        v = np.sort(g.mean_db.dropna().to_numpy())
        a_c.plot(v, np.arange(1, len(v) + 1) / max(len(v), 1), lw=1.6, color=c, label=ue_label(r))
    _shade_windows(a_t, windows, t0)
    a_t.set_title('Received level of each UE: mean |H| over the sounded band, per SRS occasion (dots) and 1-s median (lines)', pad=22)
    _clock_axis(a_t, t0); a_t.set_ylabel('|H| (dB, arbitrary reference)')
    a_f.set_title('Frequency response: mean |H| per ' + ('subcarrier' if FREQ_SC else 'RB'))
    a_f.set_xlabel(FREQ_LABEL); a_f.set_ylabel('|H| (dB)')
    a_c.set_title('Distribution of the per-occasion level (CDF)'); a_c.set_xlabel('|H| (dB)'); a_c.set_ylabel('Probability')
    for ax in (a_t, a_f, a_c):
        ax.grid(True, alpha=0.3); _legend(ax, table.rnti.nunique())
    plt.tight_layout(); return fig

def plot_frequency(fstats, colors, weak):
    """Frequency: response with p10-p90 and min-max bands, temporal variability per RB, weak RBs."""
    fig, axes = plt.subplots(2, 1, figsize=(15, 10), sharex=True)
    for r, st_ in fstats.items():
        c = colors.get(r); x = st_.index.to_numpy(); ok = st_['mean'].notna().to_numpy()
        axes[0].fill_between(x[ok], st_['min'][ok], st_['max'][ok], color=c, alpha=0.08, lw=0)
        axes[0].fill_between(x[ok], st_['p10'][ok], st_['p90'][ok], color=c, alpha=0.25, lw=0)
        axes[0].plot(x[ok], st_['mean'][ok], '-', lw=1.6, color=c, label=f'{ue_label(r)} mean')
        w = weak.get(r, [])
        if len(w):
            axes[0].plot(w, st_['mean'].reindex(w), 'v', ms=6, color=c, label=f'{ue_label(r)} weak ({len(w)})')
        cv = st_['cv'].to_numpy(); axes[1].plot(x[ok], cv[ok], '-', lw=1.4, color=c, label=ue_label(r))
        thr = 2 * np.nanmedian(cv)
        hi = x[ok][cv[ok] > thr]
        axes[1].axhline(thr, color=c, ls=':', lw=0.9)
        if len(hi):
            axes[1].plot(hi, cv[hi], 'x', ms=8, color=c, label=f'{ue_label(r)} unstable ({len(hi)})')
    axes[0].set_title('Frequency response: mean |H| (line), 10th-90th percentile (dark band), min-max (light band)')
    axes[0].set_ylabel('|H| (dB)')
    axes[1].set_title('Variability over time specific to each ' + ('subcarrier' if FREQ_SC else 'RB')
                      + ' (band-wide level changes removed); dotted: 2 x median threshold')
    axes[1].set_ylabel('CV (dimensionless)'); axes[1].set_xlabel(FREQ_LABEL)
    for ax in axes:
        ax.grid(True, alpha=0.3); _legend(ax, 2 * len(fstats))
    plt.tight_layout(); return fig

def plot_time(table, windows, t0, bin_s, outliers, colors):
    """Time: level with per-bin p5-p95 band, level histogram, outliers per second, spectrum of the level."""
    fig = plt.figure(figsize=(15, 11))
    gs = fig.add_gridspec(3, 2, height_ratios=[1.2, 1, 1])
    a_l = fig.add_subplot(gs[0, :]); a_h = fig.add_subplot(gs[1, 0]); a_s = fig.add_subplot(gs[1, 1])
    a_o = fig.add_subplot(gs[2, :])
    for r, g in table.groupby('rnti'):
        c = colors.get(r); t = g.t.to_numpy() - t0; v = g.mean_db.to_numpy()
        b = np.floor(t / bin_s)
        q = pd.Series(v).groupby(b).quantile([0.05, 0.5, 0.95]).unstack()
        bc = (q.index.to_numpy() + 0.5) * bin_s
        a_l.fill_between(bc, q[0.05], q[0.95], color=c, alpha=0.2, lw=0, step='mid')
        a_l.plot(bc, q[0.5], '-', lw=1.6, color=c, drawstyle='steps-mid', label=f'{ue_label(r)} median')
        a_h.hist(v[np.isfinite(v)], bins=80, histtype='step', lw=1.4, color=c, label=ue_label(r))
        if len(v) > 16:
            dt = float(np.median(np.diff(t)))
            x = v[np.isfinite(v)] - np.nanmean(v)
            spec = np.abs(np.fft.rfft(x * np.hanning(len(x)))) / len(x)
            fr = np.fft.rfftfreq(len(x), d=dt)
            a_s.semilogy(fr[1:], spec[1:] + 1e-9, lw=1.0, color=c, label=ue_label(r))
        if r in outliers:
            xo, yo = outliers[r]; a_o.plot(xo, yo, '-', lw=1.2, color=c, label=ue_label(r), drawstyle='steps-mid')
    _shade_windows(a_l, windows, t0); _shade_windows(a_o, windows, t0, label=False)
    a_l.set_title(f'Level per {bin_s:g}-s bin: median (line) and 5th-95th percentile of the occasions (band)', pad=22)
    _clock_axis(a_l, t0); a_l.set_ylabel('|H| (dB)')
    a_h.set_title('Histogram of the per-occasion level'); a_h.set_xlabel('|H| (dB)'); a_h.set_ylabel('Occasions')
    a_s.set_title('Spectrum of the level (periodic variations)'); a_s.set_xlabel('Frequency (Hz)'); a_s.set_ylabel('Amplitude (dB units)')
    a_o.set_title('Glitches: values deviating by more than 4 std from the mean of their RB, per second')
    _clock_axis(a_o, t0); a_o.set_ylabel('Outlier values / s')
    for ax in (a_l, a_h, a_s, a_o):
        ax.grid(True, alpha=0.3); _legend(ax, table.rnti.nunique())
    plt.tight_layout(); return fig

def plot_channel(metrics, tcorr, colors):
    """Channel: power delay profile, frequency correlation (coherence bandwidth), temporal correlation."""
    fig, axes = plt.subplots(1, 3, figsize=(16, 5.5))
    unit = 'subcarriers' if FREQ_SC else 'RB'
    for r, m in metrics.items():
        c = colors.get(r)
        if m is not None:
            sel = (m['tau_ns'] > -500) & (m['tau_ns'] < 1500)
            axes[0].plot(m['tau_ns'][sel], m['pdp_db'][sel], lw=1.5, color=c, label=f"{ue_label(r)} · τrms {m['tau_rms_ns']:.0f} ns")
            axes[1].plot(m['lags_f'], m['corr'], lw=1.5, color=c,
                         label=f"{ue_label(r)} · Bc0.9 {m['bc90']} · Bc0.5 {m['bc50']} {unit}")
        lag, rho = tcorr.get(r, ([], []))
        if len(lag):
            axes[2].plot(lag, rho, 'o-', ms=3, lw=1.3, color=c, label=ue_label(r))
    axes[0].set_title('Power delay profile (paths)'); axes[0].set_xlabel('Delay relative to the mean timing (ns)')
    axes[0].set_ylabel('Power (dB, peak = 0)'); axes[0].set_ylim(-35, 2)
    axes[1].set_title('Frequency correlation (coherence bandwidth)'); axes[1].set_xlabel(f'Frequency offset Δ ({unit})')
    axes[1].set_ylabel('|R(Δ)|'); axes[1].set_ylim(0, 1.05)
    for lv in (0.9, 0.5):
        axes[1].axhline(lv, ls='--', color='grey', lw=0.8)
    axes[2].set_title('Temporal correlation (coherence time)'); axes[2].set_xlabel('Time lag (s)')
    axes[2].set_ylabel('|ρ(lag)|'); axes[2].set_ylim(0, 1.05)
    for ax in axes:
        ax.grid(True, alpha=0.3); _legend(ax, len(metrics))
    plt.tight_layout(); return fig

def plot_timing(table, resid, fidx, occ, occ_rnti, n_f, windows, t0, bin_s, colors, heat_rnti):
    """Timing & phase: delay over time, residual phase spread per RB, residual phase map (one UE), phase linearity."""
    fig, axes = plt.subplots(2, 2, figsize=(15, 10))
    for r, g in table.groupby('rnti'):
        c = colors.get(r); t = g.t.to_numpy() - t0
        axes[0, 0].plot(t, g.delay_ns, '.', ms=2, alpha=0.3, color=c)
        x, y = _per_second(t, g.delay_ns.to_numpy()); axes[0, 0].plot(x, y, lw=1.5, color=c, label=ue_label(r))
        m = (occ_rnti == r) & np.isfinite(resid)
        z = np.exp(1j * resid[m].astype(np.float64)); k = fidx[m].astype(np.int64)
        R = np.abs(np.bincount(k, weights=z.real, minlength=n_f) + 1j * np.bincount(k, weights=z.imag, minlength=n_f))
        cnt = np.bincount(k, minlength=n_f)
        with np.errstate(invalid='ignore', divide='ignore'):
            circ = np.sqrt(-2 * np.log(np.clip(R / cnt, 1e-12, 1)))
        circ[cnt == 0] = np.nan
        axes[0, 1].plot(np.arange(n_f), circ, lw=1.4, color=c, label=ue_label(r))
        x, y = _per_second(t, g.linearity.to_numpy()); axes[1, 1].plot(x, y, lw=1.5, color=c, label=ue_label(r))
    # residual phase map of one UE: circular mean per (frequency index, time bin)
    m = (occ_rnti == heat_rnti) & np.isfinite(resid)
    if m.any():
        ts = table.t.to_numpy()[occ[m]] - t0
        nb = int(np.floor(ts.max() / bin_s)) + 1
        cell = fidx[m].astype(np.int64) * nb + np.clip((ts / bin_s).astype(np.int64), 0, nb - 1)
        z = np.exp(1j * resid[m].astype(np.float64))
        sre = np.bincount(cell, weights=z.real, minlength=n_f * nb); sim = np.bincount(cell, weights=z.imag, minlength=n_f * nb)
        grid = np.where(np.bincount(cell, minlength=n_f * nb) > 0, np.degrees(np.arctan2(sim, sre)), np.nan).reshape(n_f, nb)
        im = axes[1, 0].imshow(grid, aspect='auto', origin='lower', cmap='twilight', vmin=-180, vmax=180,
                               extent=[0, nb * bin_s, 0, n_f], interpolation='nearest')
        plt.colorbar(im, ax=axes[1, 0], label='Residual phase (°)')
    _shade_windows(axes[0, 0], windows, t0); _shade_windows(axes[1, 1], windows, t0, label=False)
    axes[0, 0].set_title('Timing: delay estimated from the phase slope across the band', pad=22)
    _clock_axis(axes[0, 0], t0); axes[0, 0].set_ylabel('Delay (ns)')
    axes[0, 1].set_title('Residual phase stability per ' + ('subcarrier' if FREQ_SC else 'RB') + ' (circular std over time)')
    axes[0, 1].set_xlabel(FREQ_LABEL); axes[0, 1].set_ylabel('Circular std (rad)')
    axes[1, 0].set_title(f'Residual phase map of {ue_label(heat_rnti)} ({bin_s:g}-s bins)')
    _clock_axis(axes[1, 0], t0); axes[1, 0].set_ylabel(FREQ_LABEL)
    axes[1, 1].set_title('Phase linearity across the band per occasion (1 = linear phase)')
    _clock_axis(axes[1, 1], t0); axes[1, 1].set_ylabel('R'); axes[1, 1].set_ylim(0, 1.05)
    for ax in (axes[0, 0], axes[0, 1], axes[1, 1]):
        ax.grid(True, alpha=0.3); _legend(ax, table.rnti.nunique())
    plt.tight_layout(); return fig

def plot_branches(table, comps, branch_resp):
    """Antennas, ports, slots, compared within each UE: per-occasion level (dB) per branch, and the frequency
    response per RX antenna. comps = [(rnti, column, label)] with several values of column for that UE."""
    dims = []
    for k, lab in (('ant', 'RX antenna'), ('port', 'SRS port'), ('slot', 'Slot')):
        ues = [r for r, kk, _ in comps if kk == k]
        if ues:
            dims.append((k, lab, ues))
    n = len(dims) + (1 if branch_resp else 0)
    fig, axes = plt.subplots(1, max(n, 1), figsize=(5.4 * max(n, 1), 5), squeeze=False)
    axes = axes[0]
    for ax, (k, lab, ues) in zip(axes, dims):
        data, labels = [], []
        for r in ues:
            g = table[table.rnti == r]
            for v in sorted(g[k].unique()):
                data.append(g.loc[g[k] == v, 'mean_db'].dropna().to_numpy()); labels.append(f'{ue_label(r)}\n{lab.split()[-1]} {v}')
        ax.boxplot(data, tick_labels=labels, showfliers=False)
        ax.set_title(f'Level per {lab}, within each UE'); ax.set_ylabel('|H| (dB)'); ax.grid(True, alpha=0.3, axis='y')
        ax.tick_params(axis='x', labelsize=8)
    if branch_resp:
        ax = axes[len(dims)]
        for (r, a), (x, y) in sorted(branch_resp.items()):
            ax.plot(x, y, lw=1.5, label=f'{ue_label(r)} Ant {a}')
        ax.set_title('Frequency response per RX antenna'); ax.set_xlabel(FREQ_LABEL); ax.set_ylabel('|H| (dB)')
        ax.grid(True, alpha=0.3); _legend(ax, len(branch_resp))
    plt.tight_layout(); return fig

def _fx(*eqs, note=None, analysis=None):
    """Render the math definition(s) + an analysis guide explaining the figure."""
    with st.expander("🧮 Formulas / definitions", expanded=True):
        for e in eqs:
            st.latex(e)
        if note:
            st.caption(note)
    if analysis:
        with st.expander("🔎 Reading & analysis (network use · anomalies)", expanded=True):
            st.markdown(analysis)

# ===================== UI =====================
st.markdown("# 📊 CSI Visualizer v9.0")
st.markdown("Analysis of the **uplink channel estimates** (SRS) logged by the gNB: one complex value H per UE, RX "
            "antenna, SRS port and RB, every SRS occasion. Start with **🧭 Start here**, then follow the tabs from left "
            "to right.")

TAB_NAMES = ["🧭 Start here", "👥 UEs", "📊 Frequency", "🔥 Heatmap", "⏱️ Time", "📶 Channel", "🕒 Timing & phase",
             "📡 Antennas, ports & slots"]
_args = _cli_args()
if _args.tz:
    from zoneinfo import ZoneInfo
    DISPLAY_TZ = ZoneInfo(_args.tz)
st.sidebar.header("📈 Display")
hm_window = st.sidebar.slider("Time bin (s) of the heatmaps and time statistics", 1, 60, 10, 1)
hm_per_ant = st.sidebar.checkbox("Heatmaps per antenna (else mean over antennas)", value=True)
hm_db = st.sidebar.checkbox("Magnitude heatmap in dB", value=True)
excl_unsounded = st.sidebar.checkbox("Exclude never-sounded RBs (all zero)", value=True,
                                     help="RBs whose CSI is zero in every row (outside the SRS bandwidth, e.g. RB 132 "
                                          "of a 133-PRB BWP with a 132-RB SRS): left out of every view")
win_file = st.sidebar.file_uploader("Experiment windows (csi_windows.json, optional)", type=['json'],
                                    help="Written by the nador / 5g_ansible CSI collection next to the CSI files: "
                                         "drawn on the time views (RAN node clock, same as the CSI markers)")
gap_threshold = st.sidebar.slider("Gap threshold (s)", 0.1, 10.0, 1.0, 0.1,
                                  help="A gap = no CSI row for longer than this (logger stopped, UE gone)")
with st.sidebar.expander("⚙️ Advanced"):
    scs_mu = st.selectbox("Numerology (µ)", [0, 1, 2, 3], format_func=lambda x: f"{Numerology.SCS_MAP[x]} kHz", index=1,
                          help="Subcarrier spacing: converts the phase slope into a delay and RB offsets into Hz")
    st.caption("Guard-band correction, for logger v3 files only (v3.1 files are already corrected): the v3 logger "
               "reads the DC-centred SRS buffer without the FFT/2 - 6·N_RB offset. E.g. rfsim/b210 (-E): 1536 / 106, "
               "n3xx: 2048 / 106, aw2s: 2048 / 133. 0 = no correction.")
    gb_fft = st.number_input("FFT size (ofdm_symbol_size)", min_value=0, max_value=8192, value=0, step=128)
    gb_nrb = st.number_input("Carrier N_RB", min_value=0, max_value=275, value=0, step=1)
    _gb_placeholder = st.empty()
st.sidebar.divider()
st.sidebar.header("📡 Source")
LIVE = st.sidebar.radio("Source", ["Upload file", "Live file"], index=1 if _args.live else 0,
                        horizontal=True) == "Live file"
if LIVE:
    live_path = st.sidebar.text_input("CSV being written (path on this host)", value=_args.live)
    live_window = st.sidebar.slider("Window (s)", 10, 900, min(max(_args.window, 10), 900), 10)
    live_refresh = st.sidebar.slider("Refresh (s)", 2, 60, min(max(_args.refresh, 2), 60), 1)
    live_auto = st.sidebar.checkbox("Auto-refresh", value=True)
    live_views = st.sidebar.multiselect("Views", TAB_NAMES, default=["🔥 Heatmap", "⏱️ Time"],
                                        help="Every selected view is recomputed at each refresh")
    st.sidebar.button("Refresh now")
st.sidebar.divider()

if not LIVE:
    uploaded_file = st.file_uploader("📂 Upload CSI CSV", type=['csv'])
    if uploaded_file is None:
        st.info("Upload a CSI CSV file (6-col or 8-col format)"); st.stop()

    with st.spinner("⚡ Parsing (vectorized)..."):
        parsed_data = parse_csi_streaming(uploaded_file.getvalue())
        if parsed_data is None:
            st.error("Parse failed - check CSV format"); st.stop()
else:
    if not live_path:
        st.info("Enter the path of the CSV being written"); st.stop()
    _tail = _live_tail(live_path)
    _tail.poll(live_window)
    st.session_state["live_key_shown"] = _tail.key()

    # Status line refreshed every live_refresh s; a full rerun is triggered only when a new
    # complete batch arrived (fragment runs do not block the widgets)
    @st.fragment(run_every=float(live_refresh) if live_auto else None)
    def _live_watch():
        exists = _tail.poll(live_window)
        k = _tail.key()
        if k != st.session_state.get("live_key_shown"):
            st.rerun()
        if not exists:
            st.warning(f"⏳ Waiting for {live_path}"); return
        age = time.time() - getattr(_tail, "mtime", time.time())
        last = _fmt_marker(k[2], b'UTC' in (_tail.json_hdr or b'')) if k[2] else "-"
        msg = (f"🔴 Live · {live_path} · {k[1]} batches in window · last batch {last} (marker time) · "
               f"file updated {age:.0f} s ago · restarts {k[0]}")
        if age > 3 * FLUSH_PERIOD_S:
            st.warning(msg + " — stream stalled?")
        else:
            st.caption(msg)
    _live_watch()

    content, live_info = _tail.snapshot()
    if live_info["batches"] == 0:
        st.info(f"Waiting for complete flush batches (the logger flushes every {FLUSH_PERIOD_S:.0f} s)"); st.stop()
    if live_info["dropped"]:
        st.warning(f"⚠️ {live_info['dropped']:,} rows dropped by the logger (ring buffer full) since the live view started")
    parsed_data = _parse_csi(content, verbose=False)
    if parsed_data is None:
        st.error("Parse failed - check CSV format"); st.stop()

_meta = parsed_data.get('metadata', {})
if parsed_data.get('sc_view') is not None:
    # granularity 'subcarrier': the RB view (complex mean of the logged subcarriers) keeps every view unchanged
    st.sidebar.header("📶 Frequency resolution")
    _sc_stats = parsed_data['sc_view']['stats']
    _res = st.sidebar.radio("Resolution", ["RB", "Subcarrier"], horizontal=True,
                            help="RB: complex mean of the logged subcarriers of each RB. "
                                 "Subcarrier: frequency axis = 12·rb + sc.")
    st.sidebar.caption(f"Subcarrier file: {_sc_stats['sc_rows']:,} rows, sc logged {_sc_stats['sc_list']}, "
                       f"subcarrier_sampling {_meta.get('subcarrier_sampling', '?')}"
                       + (f", SRS comb {_meta['srs_comb']} (pilots only)" if 'srs_comb' in _meta else ""))
    if _sc_stats['sc_rows'] > SC_ROWS_WARN:
        st.warning(f"⚠️ {_sc_stats['sc_rows']:,} subcarrier rows: high memory use "
                   f"(live mode: reduce the window)")
    if _res == "Subcarrier":
        parsed_data = parsed_data['sc_view']
        FREQ_LABEL = 'Subcarrier index (12·rb + sc)'
        FREQ_SC = True
        if len(_sc_stats['sc_list']) < 12:
            st.info("Subcarriers that are not logged (subcarrier_sampling, SRS comb) are gaps in the profiles; "
                    "heatmaps show only the subcarriers with data (ticks = real 12·rb + sc indices).")
stats = parsed_data['stats']
# v3.1 files: RB indices already offset-corrected (OAI: first_carrier_offset; OCUDU: no DC-centred buffer)
_v31 = 'first_carrier_offset' in _meta or str(_meta.get('format_version', '')) == '3.1'
MARKERS_UTC = 'UTC' in str(_meta.get('timestamp', ''))
_ts_all = parsed_data['timestamps']
_t_ref = float(np.nanmin(_ts_all)) if len(_ts_all) and np.isfinite(_ts_all).any() else time.time()
TIME_LABEL = f"Local time ({_tz_name(_t_ref)}, from UTC markers)" if MARKERS_UTC else 'gNB local time'

st.sidebar.header("🎛️ Selection")
rntis_list = [f"0x{r:04x}" for r in stats['rnti_list']]
rntis_selected = st.sidebar.multiselect("UEs (RNTI)", rntis_list, default=rntis_list,
                                        help="Views of the selected UEs; the 👥 UEs tab always shows every UE")
rntis_int = [int(r, 16) for r in rntis_selected] if rntis_selected else stats['rnti_list']
slots_list = [f"Slot {s}" for s in stats['slot_list']]
slots_selected = st.sidebar.multiselect("Slots", slots_list, default=slots_list)
slots_int = [int(s.split()[1]) for s in slots_selected] if slots_selected else stats['slot_list']
ants_list = [f"Ant {a}" for a in stats['ant_list']]
ants_selected = st.sidebar.multiselect("RX antennas", ants_list, default=ants_list)
ants_int = [int(a.split()[1]) for a in ants_selected] if ants_selected else stats['ant_list']
ports_list = [f"Port {p}" for p in stats['port_list']]
ports_selected = st.sidebar.multiselect("TX ports", ports_list, default=ports_list)
ports_int = [int(p.split()[1]) for p in ports_selected] if ports_selected else stats['port_list']
ue_colors = ue_palette(stats['rnti_list'])          # stable colours across tabs, distinct for any number of UEs

# Guard-band correction: logged RB r holds buffer subcarriers 12r..12r+11, i.e. real subcarriers
# 12r - off .. 12r + 11 - off with off = FFT/2 - 6*N_RB.
rb_keep = np.ones(len(parsed_data['rbs']), dtype=bool)
rbs_all = parsed_data['rbs']
if _v31:
    _gb_placeholder.info("Logger v3.1 file: RB indices already offset-corrected "
                         + (f"(FFT {_meta.get('ofdm_symbol_size')}, first_carrier_offset {_meta.get('first_carrier_offset')}); "
                            if 'first_carrier_offset' in _meta else f"(source {_meta.get('source', '?')}); ")
                         + "guard-band inputs ignored")
elif gb_fft > 0 and gb_nrb > 0:
    off = gb_fft // 2 - 6 * gb_nrb
    if off < 0:
        st.sidebar.error("FFT/2 < 6·N_RB: inconsistent values, no correction applied")
    else:
        g_full = off // 12                       # logged RBs entirely in the guard band
        g_drop = g_full if off % 12 == 0 else g_full + 1   # + partial RB when not RB-aligned
        guard = rbs_all < g_full
        if guard.any():
            nz = float((parsed_data['mags'][guard] > 0).mean())
            if nz > 0.01:
                st.sidebar.error(f"{nz:.1%} non-zero values in RBs 0..{g_full-1}: "
                                 "FFT/N_RB probably wrong for this file")
        rb_keep = rbs_all >= g_drop
        first_kept = rbs_all == g_drop
        if first_kept.any() and float((parsed_data['mags'][first_kept] == 0).mean()) > 0.5:
            st.sidebar.error(f"RB {g_drop} (first kept) is mostly zero: offset too small, "
                             "FFT/N_RB probably wrong for this file")
        if off % 12 == 0:
            rbs_all = (rbs_all - g_full).astype(rbs_all.dtype)
            st.sidebar.success(f"Offset {off} sc = {g_full} RB: RBs renumbered (logged r -> real r-{g_full}); "
                               f"real RBs {gb_nrb-g_full}..{gb_nrb-1} were never logged")
        else:
            st.sidebar.warning(f"Offset {off} sc = {g_full} RB + {off%12} sc: RBs 0..{g_drop-1} dropped; each "
                               f"remaining logged RB r mixes {off%12} sc of real RB r-{g_full+1} and {12-off%12} sc of "
                               f"real RB r-{g_full} (indices NOT renumbered). Fix the logger for exact per-RB CSI.")

# Never-sounded RBs: zero in every row of the selected slots / antennas / ports (all UEs)
mask_dims = (np.isin(parsed_data['slots'], slots_int) & np.isin(parsed_data['ants'], ants_int)
             & np.isin(parsed_data['ports'], ports_int))
_rb_i = rbs_all.astype(np.int64)
_rb_rows = np.bincount(_rb_i[mask_dims], minlength=int(_rb_i.max()) + 1)
_rb_nz = np.bincount(_rb_i[mask_dims], weights=(parsed_data['mags'][mask_dims] > 0), minlength=int(_rb_i.max()) + 1)
unsounded = np.flatnonzero((_rb_rows > 0) & (_rb_nz == 0))
if len(unsounded):
    if excl_unsounded:
        rb_keep = rb_keep & ~np.isin(_rb_i, unsounded)
    st.sidebar.caption(f"Never-sounded RBs ({'excluded' if excl_unsounded else 'kept'}): "
                       + ", ".join(str(int(r)) for r in unsounded[:20]) + (" ..." if len(unsounded) > 20 else ""))

# Experiment windows: [(name, ran_start_epoch, ran_end_epoch)] of one level
exp_windows = []
if win_file is not None:
    try:
        _wj = json.loads(win_file.getvalue().decode())
        _levels = sorted({w.get('level', 'window') for w in _wj.get('windows', [])})
        _lvl = st.sidebar.selectbox("Window level", _levels, index=_levels.index('section') if 'section' in _levels else 0)
        for w in _wj.get('windows', []):
            if w.get('level', 'window') == _lvl and 'ran_start_epoch' in w and 'ran_end_epoch' in w:
                _name = str(w.get('window_id', w.get('step', 'window'))).split('__', 1)[-1]
                exp_windows.append((_name, float(w['ran_start_epoch']), float(w['ran_end_epoch'])))
        exp_windows.sort(key=lambda x: x[1])
    except Exception as e:
        st.sidebar.error(f"csi_windows.json not readable: {e}")

mask = rb_keep & (np.isin(parsed_data['rbtis'], rntis_int) & mask_dims)
mask_all_ues = rb_keep & mask_dims          # every UE, same slot / antenna / port / RB selection
mags_f = parsed_data['mags'][mask]; slots_f = parsed_data['slots'][mask]; ants_f = parsed_data['ants'][mask]
rbs_f = rbs_all[mask]; frames_f = parsed_data['frames'][mask]; ts_f = parsed_data['timestamps'][mask]
rbtis_f = parsed_data['rbtis'][mask]
st.sidebar.metric("Selected rows", f"{len(mags_f):,}")
gaps = detect_gaps(ts_f, gap_threshold)
if gaps:
    st.sidebar.warning(f"⚠️ {len(gaps)} gaps (see 🧭 Start here)")
else:
    st.sidebar.success("✅ No gaps")
if len(mags_f) == 0:
    st.error("No data matches the selection"); st.stop()

# Live mode: only the selected views are computed (all tabs are rendered at every rerun)
_shown = [i for i, n in enumerate(TAB_NAMES) if not LIVE or n in live_views]
if not _shown:
    st.info("Select at least one view in the sidebar"); st.stop()
tabs = dict(zip(_shown, st.tabs([TAB_NAMES[i] for i in _shown])))

# ---------- analysis shared by the views (every UE; the views select their UEs) ----------
scs_hz = Numerology.SCS_MAP[scs_mu] * 1e3
freq_unit_hz = scs_hz if FREQ_SC else 12 * scs_hz       # Hz per unit of the frequency index
spf = 10 * 2 ** scs_mu                                   # slots per frame
_t0 = float(np.nanmin(parsed_data['timestamps']))
if any(i in tabs for i in (0, 1, 2, 4, 5, 6, 7)):
    A = {k: parsed_data[k][mask_all_ues] for k in ('mags', 'phases', 'rbtis', 'frames', 'slots', 'timestamps', 'ants', 'ports')}
    A['f'] = rbs_all[mask_all_ues]
    occ_all, occ_tab, resid_all, f_step = occasion_table(A['mags'], A['phases'], A['f'], A['rbtis'], A['frames'], A['slots'],
                                                         A['timestamps'], A['ants'], A['ports'], freq_unit_hz)
    occ_rnti = occ_tab.rnti.to_numpy()[occ_all]
    n_f = int(A['f'].max()) + 1
    nz_all = A['mags'] > 0
    with np.errstate(divide='ignore'):
        db_all = np.where(nz_all, 20 * np.log10(np.maximum(A['mags'], 1e-12)), np.nan)
    health = srs_health(occ_tab, spf, Numerology.SLOT_DURATION_MAP[scs_mu] / 1e3)
    # rows of each UE as index arrays: one sort instead of one pass over every row per UE
    _order = np.argsort(A['rbtis'], kind='stable')
    _keys = A['rbtis'][_order]
    U = {}                                                 # per-UE results
    for r in sorted(occ_tab.rnti.unique()):
        idx = _order[np.searchsorted(_keys, r, 'left'):np.searchsorted(_keys, r, 'right')]
        g = occ_tab[occ_tab.rnti == r]
        M, sub = occasion_matrix(occ_all, A['f'], A['mags'], A['phases'], occ_tab, r, n_f, rows_idx=idx)
        Mres, _ = occasion_matrix(occ_all, A['f'], A['mags'], A['phases'], occ_tab, r, n_f, resid=resid_all, rows_idx=idx)
        dt = float(np.median(np.diff(sub.t))) if len(sub) > 2 else 0.0
        rows = idx[nz_all[idx]]
        fst = per_freq_stats(db_all[rows], A['f'][rows], n_f, occ_tab.mean_mag.to_numpy()[occ_all[rows]])
        x, y = _per_second(g.t.to_numpy(), g.mean_db.to_numpy())
        enough = len(g) >= MIN_OCC_STATS
        U[r] = {'tab': g, 'rows': idx, 'enough': enough, 'h': health[r],
                'metrics': channel_metrics(M, f_step, freq_unit_hz) if enough else None,
                'tcorr': temporal_correlation(Mres, dt) if enough else (np.array([]), np.array([])),
                'fstats': fst, 'resp': (fst.index[fst['mean'].notna()].to_numpy(), fst['mean'].dropna().to_numpy()),
                'steps': int((np.abs(np.diff(y)) > 1).sum()),
                'zero_pct': float(100 * (1 - len(rows) / max(len(idx), 1)))}
    def _rho_at(r, lag_s=1.0):
        lag, rho = U[r]['tcorr']
        return float(rho[np.argmin(np.abs(lag - lag_s))]) if len(lag) else float('nan')
    sel_U = [r for r in rntis_int if r in U]
    unit_name = 'subcarriers' if FREQ_SC else 'RB'

# ---------- 🧭 Start here ----------
if 0 in tabs:
    with tabs[0]:
        c = st.columns(6)
        c[0].metric("Rows", f"{stats['total_records']:,}")
        c[1].metric("UEs", stats['num_ues'])
        c[2].metric("Duration", f"{stats['duration']:.1f} s")
        c[3].metric("RX antennas", len(stats['ant_list']))
        c[4].metric("SRS ports", len(stats['port_list']))
        c[5].metric("Frequency axis", "subcarrier" if FREQ_SC else "RB")
        st.subheader("Key findings")
        st.caption("Computed from the data with simple rules (thresholds in brackets). Each finding lists the UEs "
                   "concerned and the tab where it can be checked. Statistical findings need at least "
                   f"{MIN_OCC_STATS} SRS occasions per UE.")
        F = []
        def _ues(rs, n=6):
            rs = sorted(rs)
            return ", ".join(ue_label(r) for r in rs[:n]) + (f" and {len(rs) - n} more" if len(rs) > n else "")
        H = {r: U[r]['h'] for r in U}
        periods = pd.Series({r: h['period_ms'] for r, h in H.items() if h['period']}).value_counts()
        if len(periods):
            F.append(("ℹ️", "SRS period: " + ", ".join(f"{p:g} ms for {n} UE{'s' if n > 1 else ''}" for p, n in periods.items())
                      + " (most frequent interval of each UE)."))
        missed = {r: h['missed'] for r, h in H.items() if h['missed']}
        other = {r: h['other'] for r, h in H.items() if h['other']}
        if not missed and not other:
            F.append(("✅", "No missed or rescheduled SRS occasion while the UEs were present."))
        if missed:
            F.append(("⚠️", f"Missed SRS occasions for {len(missed)} UE(s) ({_ues(missed)}), {sum(missed.values())} in "
                            "total: the UE was not scheduled or the logger dropped rows. → table below"))
        if other:
            F.append(("⚠️", f"SRS intervals that are not a multiple of the period for {len(other)} UE(s) ({_ues(other)}): "
                            "rescheduled SRS (reconfiguration). → table below"))
        t_first = min(h['first'] for h in H.values()); t_last = max(h['last'] for h in H.values())
        partial = [r for r, h in H.items() if h['first'] - t_first > 2 or t_last - h['last'] > 2]
        if partial:
            F.append(("ℹ️", f"{len(partial)} UE(s) present during part of the file only ({_ues(partial)}): attached late "
                            "or left early; their statistics cover their own presence. → table below"))
        absent = {r: h['absences'] for r, h in H.items() if h['absences']}
        if absent:
            F.append(("ℹ️", f"Pauses of 1 s or more in the SRS of {len(absent)} UE(s) ({_ues(absent)}): UE detached and "
                            "back, no SRS, or no CSI logged. → table below, 🔥 Heatmap"))
        short = [r for r in U if not U[r]['enough']]
        if short:
            F.append(("ℹ️", f"Too few SRS occasions (< {MIN_OCC_STATS}) for {len(short)} UE(s) ({_ues(short)}): shown, "
                            "but left out of the statistical findings and of the channel analysis."))
        if len(unsounded):
            F.append(("ℹ️", f"{'Subcarriers' if FREQ_SC else 'RBs'} never sounded (zero in every row): "
                            f"{', '.join(str(int(x)) for x in unsounded[:10])}{' ...' if len(unsounded) > 10 else ''} — "
                            f"outside the SRS bandwidth, {'excluded' if excl_unsounded else 'kept'} (sidebar)."))
        if gaps:
            F.append(("⚠️", f"{len(gaps)} gaps longer than {gap_threshold:g} s without any CSI row in the selection "
                            "(table below)."))
        ok = [r for r in U if U[r]['enough']]
        med = {r: float(np.nanmedian(U[r]['tab'].mean_db)) for r in ok}
        sel_db = {r: (U[r]['metrics'] or {}).get('selectivity_db', 0.0) for r in ok}
        if len(med) > 1:
            lo, hi = min(med, key=med.get), max(med, key=med.get)
            if med[hi] - med[lo] > 3:
                F.append(("ℹ️", f"UE levels span {med[hi] - med[lo]:.1f} dB (> 3 dB): weakest {ue_label(lo)}, strongest "
                                f"{ue_label(hi)}. Levels include the UE transmit power. → 👥 UEs"))
        dips = {r: v for r, v in sel_db.items() if v > 10}
        if dips:
            F.append(("ℹ️", f"Frequency-selective channel (dip > 10 dB in the average response) for {len(dips)} UE(s) "
                            f"({_ues(dips)}): multipath, usually the position of the UE. → 📊 Frequency, 📶 Channel"))
        if ok and all(v < 1 for v in sel_db.values()):
            F.append(("ℹ️", "Flat frequency responses (< 1 dB) for every UE: typical of RFsim without a fading model; "
                            "the channel views then carry little information."))
        rho1 = {r: _rho_at(r) for r in ok}
        static = [r for r, v in rho1.items() if np.isfinite(v) and v >= 0.99]
        moving = [r for r, v in rho1.items() if np.isfinite(v) and v < 0.9]
        if static and len(static) == len(ok):
            F.append(("✅", "Static channel for every UE (|ρ| ≥ 0.99 at 1 s): level changes are not propagation. → 📶 Channel"))
        elif static:
            F.append(("ℹ️", f"Static channel (|ρ| ≥ 0.99 at 1 s) for {len(static)} UE(s) ({_ues(static)}). → 📶 Channel"))
        if moving:
            F.append(("⚠️", f"Channel changing within a second (|ρ| < 0.9 at 1 s) for {len(moving)} UE(s) ({_ues(moving)}): "
                            "mobility or a changing environment. → 📶 Channel"))
        steps = [r for r in static if U[r]['steps']]
        if steps:
            F.append(("ℹ️", f"Level steps > 1 dB on a static channel for {len(steps)} UE(s) ({_ues(steps)}): transmit "
                            "power or receiver gain changes (power control, AGC) — compare their times with the Power "
                            "Headroom panel of Grafana. → ⏱️ Time"))
        amb_ns = 1e9 / (2 * f_step * freq_unit_hz)
        drift, bad = {}, {}
        for r in ok:
            dl = U[r]['tab'].delay_ns.dropna()
            if len(dl):
                p5, p95 = np.percentile(dl, [5, 95])
                if max(abs(p5), abs(p95)) > 0.5 * amb_ns:
                    bad[r] = max(abs(p5), abs(p95))
                elif p95 - p5 > 30:
                    drift[r] = (p5, p95)
        if drift:
            lo_, hi_ = min(v[0] for v in drift.values()), max(v[1] for v in drift.values())
            F.append(("ℹ️", f"Timing drifts by more than 30 ns for {len(drift)} UE(s) ({_ues(drift)}), between "
                            f"{lo_:.0f} and {hi_:.0f} ns: UE clock drift corrected by timing advance (saw-tooth). "
                            "→ 🕒 Timing & phase"))
        if bad:
            F.append(("⚠️", f"Delay above half of the unambiguous range ±{amb_ns:.0f} ns for {len(bad)} UE(s) "
                            f"({_ues(bad)}): timing problem. → 🕒 Timing & phase"))
        if len(stats['ant_list']) > 1:
            imb = {}
            for r in ok:
                la = U[r]['tab'].groupby('ant').mean_db.median()
                if len(la) > 1 and la.max() - la.min() > 3:
                    imb[r] = int(la.idxmin())
            if imb:
                worst = pd.Series(imb).value_counts()
                F.append(("⚠️", f"RX antennas differ by more than 3 dB for {len(imb)} UE(s) ({_ues(imb)}); weakest antenna: "
                                + ", ".join(f"Ant {a} for {n} UE(s)" for a, n in worst.items())
                                + ". The same antenna weak for every UE points to that RF chain (cable, gain). "
                                  "→ 📡 Antennas, ports & slots"))
        for icon, txt in F:
            st.markdown(f"{icon} {txt}")
        st.subheader("Data health per UE")
        st.dataframe(pd.DataFrame([{
            "UE (RNTI)": ue_label(r), "SRS occasions": H[r]['occasions'],
            "SRS period (ms)": round(H[r]['period_ms'], 3) if H[r]['period'] else None,
            "missed": H[r]['missed'], "rescheduled": H[r]['other'],
            "pauses ≥ 1 s": H[r]['absences'], "paused (s)": round(H[r]['absent_s'], 1),
            "present from": _fmt_marker(H[r]['first']), "to": _fmt_marker(H[r]['last']),
            f"sounded {unit_name}": int(U[r]['fstats']['mean'].notna().sum()),
            "zero values (%)": round(U[r]['zero_pct'], 2),
        } for r in U]), width='stretch', hide_index=True)
        st.caption("Times come from the CSI markers, written once per flush batch (5 s); the rows of a batch are spread "
                   "over its batch, so presence times and pause durations are known to about ±5 s.")
        if gaps:
            st.dataframe(pd.DataFrame([{"from": _fmt_marker(g['ts_start']), "to": _fmt_marker(g['ts_end']),
                                        "duration (s)": round(g['duration_s'], 1)} for g in gaps]), width='stretch', hide_index=True)
        with st.expander("📖 What is in this file, and how to read it", expanded=False):
            st.markdown(
                "**What is measured.** Each UE periodically sends a *Sounding Reference Signal* (SRS) over the uplink "
                "band. From it the gNB estimates the radio channel **H** — one complex number per resource block (RB, "
                "12 subcarriers), per gNB receive antenna and per UE transmit port, at each *SRS occasion*. "
                "|H| (magnitude) says how strongly the band is received, arg H (phase) how it is delayed.\n\n"
                "**What it is not.** Uplink only; arbitrary units (|H| includes the UE transmit power and the gNB "
                "gain, so compare shapes and changes, not absolute values); in RFsim the channel is ideal or a "
                "simple model, so only real radios give a physical channel.\n\n"
                "**Time axes.** Every time axis shows the clock time of the CSI markers (written by the gNB in UTC, "
                "shown in local time): note the times of the experiment steps (traffic, pings, UE moves) and match "
                "them with the curves afterwards. A `csi_windows.json` file, if available, can also be loaded in the "
                "sidebar to shade the experiment windows.\n\n"
                "**Suggested workflow.** 1) *Start here*: is the data complete? 2) *UEs*: how do the UEs compare? "
                "3) *Frequency* and *Heatmap*: is the band flat or are there dips, and do they move? 4) *Time*: steps, "
                "glitches, periodic effects. 5) *Channel*: number of paths, coherence bandwidth and time. "
                "6) *Timing & phase*: synchronisation. 7) *Antennas, ports & slots*: balance of the branches.")
            st.markdown(
                "**Glossary.** *RNTI*: radio identifier of a UE in the cell. *RB*: resource block, 12 subcarriers "
                "(360 kHz at 30 kHz spacing). *SRS occasion*: one SRS transmission of one UE, logged as one row per "
                "RB (and antenna, port). *dB*: 20·log10(|H|), so +6 dB = twice the magnitude. *Frequency-selective*: "
                "|H| varies along the band (multipath). *Coherence bandwidth Bc*: frequency span over which H stays "
                "similar. *Coherence time*: time over which H stays similar. *Delay / timing advance (TA)*: arrival "
                "time offset of the UE signal, corrected by the gNB with TA commands. *PDP*: power delay profile, "
                "power received per path delay.")

# ---------- 👥 UEs ----------
if 1 in tabs:
    with tabs[1]:
        st.info("**In one sentence:** how strongly each UE is received over time, how its level varies along the "
                "band, and how its level is distributed. Every UE of the file is shown, whatever the UE selection.")
        st.dataframe(pd.DataFrame([{
            "UE (RNTI)": ue_label(r), "median level (dB)": round(float(np.nanmedian(U[r]['tab'].mean_db)), 1),
            "p10–p90 (dB)": f"{np.nanpercentile(U[r]['tab'].mean_db, 10):.1f} – {np.nanpercentile(U[r]['tab'].mean_db, 90):.1f}",
            "level steps > 1 dB": U[r]['steps'],
            "selectivity (dB)": round(U[r]['metrics']['selectivity_db'], 1) if U[r]['metrics'] else None,
            f"deepest dip ({unit_name})": U[r]['metrics']['notch_f'] if U[r]['metrics'] else None,
        } for r in U]), width='stretch', hide_index=True)
        show_fig(plot_ues, occ_tab, {r: U[r]['resp'] for r in U}, exp_windows, _t0, ue_colors)
        _fx(r"\overline{|H|}_o = \frac{1}{K_o}\sum_{k \in o,\ |H_k|>0} |H_k| \qquad L_o = 20\log_{10}\overline{|H|}_o \ \text{(dB)}",
            note="L_o: level of SRS occasion o (mean magnitude over its K_o sounded RBs, in dB). Frequency response: "
                 "mean |H| (dB) of each RB over the whole selection. Level steps: jumps > 1 dB between consecutive 1-s "
                 "medians. Selectivity: max − min of the frequency response.",
            analysis="**How to read.** The top plot compares the UEs over time (shaded: experiment windows, if "
                     "loaded). Bottom left: one curve per UE along the band — a flat curve is a simple channel, a "
                     "deep dip is a frequency-selective channel (two paths cancelling each other at that frequency). "
                     "Bottom right: the further right, the stronger the UE.\n\n**Typical cases.** A UE several dB "
                     "below the others *with* a dip: its position (multipath), not a fault. Flat steps in time on a "
                     "static channel: power control or gain changes (check 📶 Channel |ρ| and the Grafana Power "
                     "Headroom). A level that keeps falling: the UE moves away or is being blocked.")

# ---------- 📊 Frequency ----------
if 2 in tabs:
    with tabs[2]:
        st.info("**In one sentence:** the channel along the band for the selected UEs — its shape (dips), how much "
                "it fluctuates at each frequency, and which frequencies are weak or unstable.")
        weak = {}
        for r in sel_U:
            mm = U[r]['fstats']['mean']
            weak[r] = mm.index[(mm <= mm.median() - 10).to_numpy()].to_numpy()
        show_fig(plot_frequency, {r: U[r]['fstats'] for r in sel_U}, ue_colors, weak)
        _fx(r"\mu_k = \overline{20\log_{10}|H_{o,k}|}^{\,o} \qquad p_{10,k},\ p_{90,k},\ \min_k,\ \max_k",
            r"\mathrm{CV}_k = \frac{\operatorname{std}_o\, r_{o,k}}{\operatorname{mean}_o\, r_{o,k}},\quad r_{o,k} = \frac{|H_{o,k}|}{\overline{|H|}_o} \qquad \text{unstable: } \mathrm{CV}_k > 2\,\operatorname{median}_k \mathrm{CV}_k",
            note="Per RB k over all occasions o of the UE (sounded values only). r_{o,k}: |H| relative to the mean "
                 "level of its occasion, so a power or gain change of the whole band does not count as variability. "
                 "Weak RB: mean more than 10 dB below the median of the response (triangles). Unstable RB: CV more "
                 "than twice the median CV of the band (crosses).",
            analysis="**How to read.** Top: the line is the average response, the dark band where 80 % of the "
                     "values lie, the light band the extremes. A narrow band = a stable channel. Bottom: how much each "
                     "RB fluctuates over time compared with the rest of the band (a level change of the whole band is "
                     "removed, it belongs to ⏱️ Time).\n\n**Typical cases.** A dip with a narrow "
                     "band: a stable multipath dip (fixed geometry). A wide band or a high CV on a few RBs only: "
                     "narrowband interference or noise on those RBs (low |H| inside a dip is noisier). A CV rising "
                     "across a whole region of the band: the shape of the channel changes there (a dip moving).")

# ---------- 🔥 Heatmap ----------
if 3 in tabs:
    with tabs[3]:
        st.info("**In one sentence:** the channel magnitude as a map, frequency vertically and time horizontally, "
                "one panel per UE (and per slot / antenna): the place to spot when and where something changes.")
        show_fig(plot_heatmap_mag_with_time, mags_f, rbs_f, frames_f, ts_f, ants_f, hm_window, hm_per_ant, slots=slots_f,
                 to_db=hm_db, windows=exp_windows, rntis=rbtis_f)
        _fx(r"G(k,b) = \frac{1}{N_{k,b}}\!\!\sum_{\substack{i:\,f_i=k\\ \lfloor t_i/W \rfloor=b}}\!\! |H_i| \quad (\text{dB: } 20\log_{10} G)\qquad G=\mathrm{NaN}\ \text{if}\ N_{k,b}=0",
            note="Mean magnitude per cell (frequency index k × time bin b of W seconds, sidebar), drawn as flat "
                 "cells (no smoothing). One panel per UE, slot and (option) antenna: averaging different UEs or "
                 "antennas would mix different channels. White dashed lines: experiment windows.",
            analysis="**How to read.** Horizontal bands = frequency structure (dips stay at the same RBs); a "
                     "change of colour along a vertical = an event at that time over the whole band.\n\n**Typical "
                     "cases.** A whole column brighter or darker: level step (power, gain). A dark band that moves "
                     "or appears: the propagation changed (mobility, an obstacle). Empty (blank) cells: no data "
                     "(gap, UE gone).")

# ---------- ⏱️ Time ----------
if 4 in tabs:
    with tabs[4]:
        st.info("**In one sentence:** how the level of the selected UEs evolves, how it is distributed, whether it "
                "varies periodically, and when isolated glitches occur.")
        outl = {}
        for r in sel_U:
            rows = U[r]['rows'][nz_all[U[r]['rows']]]
            fi = A['f'][rows].astype(np.int64); v = db_all[rows]
            mu, sd, _ = _grp_stats(v, fi, n_f)
            with np.errstate(invalid='ignore', divide='ignore'):
                z = np.abs(v - mu[fi]) / sd[fi]
            ts_r = A['timestamps'][rows] - _t0
            cnt = pd.Series((z > 4).astype(int)).groupby(np.floor(ts_r)).sum()
            outl[r] = (cnt.index.to_numpy(), cnt.to_numpy())
        show_fig(plot_time, occ_tab[occ_tab.rnti.isin(sel_U)], exp_windows, _t0, hm_window, outl, ue_colors)
        _fx(r"p_q(b) = Q_q\{\,L_o : \lfloor t_o/W\rfloor = b\,\},\ q \in \{5, 50, 95\} \qquad S(f) = \bigl|\mathcal{F}\{(L_o - \bar L)\,w_o\}\bigr|",
            r"\text{glitch: } \frac{\bigl|20\log_{10}|H_{o,k}| - \mu_k\bigr|}{\sigma_k} > 4",
            note="Level L_o of each occasion (👥 UEs). Bands per time bin W (sidebar). Spectrum: Hann-windowed FFT of "
                 "the occasion levels (sampling = SRS period, so up to half the SRS rate). Glitches: values more than "
                 "4 standard deviations away from the mean of their own RB, so a dip of the channel is not a glitch.",
            analysis="**How to read.** Top: the median line and its band; a narrow band = a steady level. Middle: "
                     "the histogram (several separate peaks = several levels, i.e. steps) and the spectrum (a peak = "
                     "a periodic variation at that frequency). Bottom: isolated abnormal values over time.\n\n"
                     "**Typical cases.** Steps aligned with the experiment windows: power control reacting to "
                     "traffic. A spectral peak: a periodic source (interference, scheduling pattern, rotation). "
                     "Bursts of glitches: saturation, interference bursts, logger problems.")

# ---------- 📶 Channel ----------
if 5 in tabs:
    with tabs[5]:
        st.info("**In one sentence:** the propagation channel of the selected UEs — how many paths and how spread "
                "in delay, over how much bandwidth and for how long the channel stays the same.")
        st.dataframe(pd.DataFrame([{
            "UE (RNTI)": ue_label(r),
            "τrms (ns)": round(U[r]['metrics']['tau_rms_ns'], 1) if U[r]['metrics'] else None,
            "PDP resolution (ns)": round(U[r]['metrics']['resolution_ns'], 1) if U[r]['metrics'] else None,
            f"Bc 0.9 / 0.5 ({unit_name})": f"{U[r]['metrics']['bc90']:g} / {U[r]['metrics']['bc50']:g}"
                if U[r]['metrics'] and U[r]['metrics']['bc90'] is not None and U[r]['metrics']['bc50'] is not None else None,
            "Bc 0.5 (MHz)": round(U[r]['metrics']['bc50'] * freq_unit_hz / 1e6, 2) if U[r]['metrics'] and U[r]['metrics']['bc50'] else None,
            "|ρ| at 1 s": round(_rho_at(r), 3),
        } for r in sel_U]), width='stretch', hide_index=True)
        st.caption(f"At most {OCC_CAP:,} occasions per UE, evenly spread over the file, for these three views.")
        show_fig(plot_channel, {r: U[r]['metrics'] for r in sel_U}, {r: U[r]['tcorr'] for r in sel_U}, ue_colors)
        _fx(r"P(\tau) = \frac{1}{O}\sum_{o}\Bigl|\operatorname{IFFT}_{k}\bigl\{w_k\,H_{o,k}\,e^{-j\alpha_o k}\bigr\}(\tau)\Bigr|^2 \qquad \tau_{\mathrm{rms}} = \sqrt{\tfrac{\sum P\tau^2}{\sum P} - \Bigl(\tfrac{\sum P\tau}{\sum P}\Bigr)^2}",
            r"|R(\Delta)| = \frac{1}{O}\sum_{o} \frac{\bigl|\sum_k H_{o,k+\Delta} H_{o,k}^{*}\bigr|}{\sum_k |H_{o,k}|^2} \qquad B_c(x) = \min\{\Delta : |R(\Delta)| < x\}",
            r"|\rho(\ell)| = \frac{1}{O}\sum_{o} \frac{\bigl|\sum_k \tilde H_{o+\ell,k} \tilde H_{o,k}^{*}\bigr|}{\sqrt{P_o P_{o+\ell}}} \qquad \tilde H_{o,k} = |H_{o,k}|\,e^{j\varphi^{\mathrm{res}}_{o,k}}",
            note="PDP: inverse FFT along the band of each occasion, after removing its timing slope α_o (🕒 Timing & "
                 "phase), with a Hann window w_k (sidelobes below −30 dB), so delays are relative to the mean timing. "
                 "Delay resolution ≈ 1.5 / bandwidth (table): paths closer than that are not separated; a τrms "
                 "close to or below the resolution only says that the delay spread is not resolved (it is mostly "
                 "the width of the window main lobe). τrms over the taps within 20 dB of the peak. Bc: frequency offset at which the "
                 "correlation falls below 0.9 / 0.5. |ρ|: correlation between occasions ℓ apart, on the residual-phase "
                 "CSI so that timing drift does not count as a channel change.",
            analysis="**How to read.** Left: one peak = one dominant path; extra peaks or a slow decay = more paths "
                     "(multipath). Middle: the slower the curve falls, the flatter the channel; a short Bc means "
                     "strong frequency selectivity (dips every ≈ 1/delay spread). Right: |ρ| close to 1 at all lags = "
                     "a static channel; a fast drop = mobility.\n\n**Typical cases.** Indoor or anechoic room: "
                     "τrms of the order of the resolution (paths not resolved), Bc of tens of RB, |ρ| ≈ 1. A two-path channel: a deep dip in "
                     "👥 UEs, a shorter Bc, the PDP main lobe slightly wider. A moving UE: |ρ| dropping within a "
                     "second.")

# ---------- 🕒 Timing & phase ----------
if 6 in tabs:
    with tabs[6]:
        st.info("**In one sentence:** the arrival time of each UE's signal (synchronisation) and the channel phase "
                "once the random rotation of each occasion is removed.")
        heat_r = st.selectbox("UE of the residual phase map", [ue_label(r) for r in sel_U], index=0) if sel_U else None
        if heat_r:
            show_fig(plot_timing, occ_tab[occ_tab.rnti.isin(sel_U)], resid_all, A['f'], occ_all, occ_rnti, n_f,
                     exp_windows, _t0, hm_window, ue_colors, int(heat_r, 16))
        _fx(r"\alpha_o = \arg\!\sum_{k} H_{o,k+1} H_{o,k}^{*} \qquad \tau_o = -\frac{\alpha_o}{2\pi\,\Delta f_{k}}",
            r"\varphi^{\mathrm{res}}_{o,k} = \arg\!\Bigl(H_{o,k}\, e^{-j\alpha_o k}\, e^{-j\varphi_{0,o}}\Bigr), \quad \varphi_{0,o} = \arg\!\sum_k H_{o,k} e^{-j\alpha_o k}",
            r"R_o = \Bigl|\tfrac{1}{K_o}\sum_k e^{j\varphi^{\mathrm{res}}_{o,k}}\Bigr| \qquad \sigma^{\mathrm{circ}}_k = \sqrt{-2\ln \bigl|\overline{e^{j\varphi^{\mathrm{res}}_{\cdot,k}}}\bigr|}",
            note="The raw phase of one occasion = a common rotation (random from one occasion to the next) + a "
                 "linear slope along the band (the arrival time τ) + the channel phase. α_o is the phase step "
                 "between neighbouring samples (Δf_k apart: 12·Δf per RB) and gives τ_o, unambiguous within "
                 "±1/(2Δf_k). Removing slope and rotation leaves the residual phase φres. σcirc_k: how much φres of "
                 "frequency k varies over time. R_o: how close φres is to a constant along the band in one occasion.",
            analysis="**How to read.** Top left: the delay over time; a slow ramp then a jump back is the UE clock "
                     "drifting and the gNB correcting it with a timing-advance command — normal. Top right and "
                     "bottom left: a stable residual phase (small σcirc, uniform colours along time) = a stable "
                     "channel. Bottom right: R close to 1 = a phase linear along the band (simple channel); a low but "
                     "steady R = a multipath channel whose phase jumps by about 180° through a dip (visible as a "
                     "colour change at the dip on the map).\n\n**Typical cases.** Jumps without ramps, or a delay "
                     "approaching the unambiguous range: synchronisation problem. A high σcirc on a few RBs: noise "
                     "at low |H| (inside a dip) or interference. A falling R: the channel changes.")

# ---------- 📡 Antennas, ports & slots ----------
if 7 in tabs:
    with tabs[7]:
        st.info("**In one sentence:** whether the receive antennas, the SRS ports and the slots of the selected UEs "
                "see the same level — the balance of the radio branches.")
        sub_tab = occ_tab[occ_tab.rnti.isin(sel_U)]
        comps = [(r, k, lab) for r in sel_U for k, lab in (('ant', 'RX antenna'), ('port', 'SRS port'), ('slot', 'Slot'))
                 if sub_tab.loc[sub_tab.rnti == r, k].nunique() > 1]
        if not comps:
            st.write("Nothing to compare: each selected UE has one RX antenna, one SRS port and one slot. Branches are "
                     "compared within each UE (comparing different UEs is the 👥 UEs tab), when a UE is received on "
                     "several antennas (multi-antenna RU), sounds several ports, or has SRS resources in several slots.")
        else:
            rows_b, bresp = [], {}
            for r, k, lab in comps:
                g = sub_tab[sub_tab.rnti == r]
                vals = sorted(g[k].unique())
                ref = g.loc[g[k] == vals[0], 'mean_db'].dropna().to_numpy()
                for v in vals:
                    lv = g.loc[g[k] == v, 'mean_db'].dropna().to_numpy()
                    lin = A['mags'][np.isin(occ_all, g.index[g[k] == v]) & nz_all]
                    p = mannwhitneyu(ref[_sub(len(ref), 50000)], lv[_sub(len(lv), 50000)])[1] if v != vals[0] and len(lv) and len(ref) else None
                    rows_b.append({"UE (RNTI)": ue_label(r), "branch": f"{lab} {v}", "occasions": len(lv),
                                   "median level (dB)": round(float(np.median(lv)), 1),
                                   "Δ vs first branch (dB)": round(float(np.median(lv) - np.median(ref)), 1),
                                   "CV": round(float(lin.std() / lin.mean()), 3) if len(lin) else None,
                                   "PAPR": round(float(lin.max() / lin.mean()), 2) if len(lin) else None,
                                   "Mann-Whitney p": None if p is None else float(f"{p:.3g}")})
                if k == 'ant':
                    for a in vals:
                        rows = np.isin(occ_all, g.index[g.ant == a]) & nz_all
                        mu, _, cnt = _grp_stats(db_all[rows], A['f'][rows].astype(np.int64), n_f)
                        bresp[(r, a)] = (np.flatnonzero(cnt > 0), mu[cnt > 0])
            st.dataframe(pd.DataFrame(rows_b), width='stretch', hide_index=True)
            show_fig(plot_branches, sub_tab, comps, bresp)
        _fx(r"\Delta L_b = \operatorname{median}_o L_{o,b} - \operatorname{median}_o L_{o,b_0} \qquad \mathrm{CV}_b = \frac{\sigma_b}{\mu_b} \qquad \mathrm{PAPR}_b = \frac{\max |H|}{\mu_b}",
            r"U = \sum_{i}\sum_{j} S(x_i, y_j),\quad S=\begin{cases}1 & x_i>y_j\\ \tfrac12 & x_i=y_j\\ 0 & x_i<y_j\end{cases}",
            note="Within each UE, per branch b (antenna, port or slot): level difference with the first branch b0 "
                 "of that UE, coefficient of variation and peak-to-average ratio of |H|, and the Mann-Whitney test "
                 "(are the two level distributions the same?) on the per-occasion levels.",
            analysis="**How to read.** Branches of the same radio should be within a few dB; the boxes show the "
                     "spread of the per-occasion levels.\n\n**Typical cases.** One RX antenna several dB lower on "
                     "every UE: RF chain, cable or gain problem on that antenna. A port weaker for one UE only: the "
                     "UE's antennas or orientation. p < 0.05 means the difference is statistically real (with many "
                     "occasions even a small difference is) — look at Δ in dB to judge whether it matters.")

st.markdown(f"**v9.0** | {len(mags_f):,} selected rows | vectorized ✅")
