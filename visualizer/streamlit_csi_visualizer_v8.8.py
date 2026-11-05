#!/usr/bin/env python3
"""
CSI Visualizer v8.8 - VECTORIZED & ADAPTIVE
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
      streamlit run streamlit_csi_visualizer_v8.8.py -- --live /path/csi_per_rb.csv [--window 120] [--refresh 10]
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
from scipy.stats import gaussian_kde, mannwhitneyu
import warnings
warnings.filterwarnings('ignore')

st.set_page_config(page_title="CSI Visualizer v8.8", page_icon="📊", layout="wide", initial_sidebar_state="expanded")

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
        k = np.clip(np.searchsorted(marker_lines, L, "right") - 1, 0, len(marker_lines)-1)
        t_end = marker_ts[k]
        prev_ts = np.concatenate([[marker_ts[0] - FLUSH_PERIOD_S], marker_ts[:-1]])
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
    # streamlit run streamlit_csi_visualizer_v8.8.py -- --live PATH --window S --refresh S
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

# ===================== PLOTS =====================
def plot_distribution(mags):
    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    nb = min(120, max(20, len(mags)//1000 + 10))
    counts, edges = np.histogram(mags, bins=nb)
    centers = (edges[:-1] + edges[1:]) / 2
    axes[0, 0].bar(centers, counts, width=(edges[1]-edges[0]), color='steelblue', edgecolor='black', alpha=0.7)
    axes[0, 0].set_title(f'Histogram ({len(mags):,})'); axes[0, 0].set_xlabel(U_MAG); axes[0, 0].set_ylabel('Count'); axes[0, 0].grid(True, alpha=0.3)
    fine_c, fine_e = np.histogram(mags, bins=1024)
    cdf = np.cumsum(fine_c) / fine_c.sum()
    axes[0, 1].plot(fine_e[1:], cdf, linewidth=2, color='steelblue')
    axes[0, 1].set_title('CDF'); axes[0, 1].set_xlabel(U_MAG); axes[0, 1].set_ylabel('Probability'); axes[0, 1].grid(True, alpha=0.3)
    axes[1, 0].boxplot(mags[_sub(len(mags))], vert=True)
    axes[1, 0].set_title('Box Plot'); axes[1, 0].set_ylabel(U_MAG); axes[1, 0].grid(True, alpha=0.3, axis='y')
    axes[1, 1].bar(centers, counts/counts.sum()/(edges[1]-edges[0]), width=(edges[1]-edges[0]), alpha=0.5, color='steelblue', edgecolor='black')
    try:
        sample = mags[_sub(len(mags), 5000)]
        kde = gaussian_kde(sample); x = np.linspace(mags.min(), mags.max(), 400)
        axes[1, 1].plot(x, kde(x), 'r-', linewidth=2, label='KDE'); axes[1, 1].legend()
    except Exception: pass
    axes[1, 1].set_title('Density + KDE'); axes[1, 1].set_xlabel(U_MAG); axes[1, 1].set_ylabel('Density'); axes[1, 1].grid(True, alpha=0.3)
    plt.tight_layout(); return fig

def plot_per_rb(mags, rbs):
    n_rb = int(rbs.max()) + 1                          # data-driven (100, 200, ...)
    mean, std, cnt = _grp_stats(mags, rbs, n_rb)
    x = np.arange(n_rb)
    mins = np.full(n_rb, np.nan); maxs = np.full(n_rb, np.nan)
    np.fmin.at(mins, rbs, mags); np.fmax.at(maxs, rbs, mags)
    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    axes[0, 0].bar(x, mean, edgecolor='black', alpha=0.7, color='steelblue')
    axes[0, 0].set_title('Mean / RB'); axes[0, 0].set_xlabel(FREQ_LABEL); axes[0, 0].set_ylabel(U_MAG); axes[0, 0].grid(True, alpha=0.3, axis='y')
    axes[0, 1].plot(x, std, 'o-', linewidth=2, markersize=4, color='steelblue')   # was Variance -> Std
    axes[0, 1].set_title('Std Dev / RB'); axes[0, 1].set_xlabel(FREQ_LABEL); axes[0, 1].set_ylabel(U_STD); axes[0, 1].grid(True, alpha=0.3)
    axes[1, 0].errorbar(x, mean, yerr=std, fmt='o-', linewidth=2, markersize=4, color='steelblue', capsize=3, alpha=0.7)
    axes[1, 0].set_title('Mean ± Std'); axes[1, 0].set_xlabel(FREQ_LABEL); axes[1, 0].set_ylabel(U_MAG); axes[1, 0].grid(True, alpha=0.3)
    axes[1, 1].fill_between(x, mins, maxs, alpha=0.3, color='steelblue', label='Range')
    axes[1, 1].plot(x, mean, 'o-', linewidth=2, color='steelblue', label='Mean')
    axes[1, 1].set_title('Range / RB'); axes[1, 1].set_xlabel(FREQ_LABEL); axes[1, 1].set_ylabel(U_MAG); axes[1, 1].legend(); axes[1, 1].grid(True, alpha=0.3)
    plt.tight_layout(); return fig

def _heatmap_facets(groups, values, rbs, tsec, t0, window, n_rb, n_bins, cmap, cbar_label, title_base):
    n = len(groups)
    fig, axs = plt.subplots(n, 1, figsize=(15, max(5, 4.2 * n)), squeeze=False)
    axs = axs[:, 0]
    for k, (label, mask) in enumerate(groups):
        grid = _timebin_grid(values[mask], rbs[mask], tsec[mask], window, n_rb, n_bins)
        grid, idx = _compact_freq(grid, 0)
        y0, y1 = (-0.5, len(idx) - 0.5) if idx is not None else (0, n_rb)
        im = axs[k].imshow(grid, aspect='auto', cmap=cmap, origin='lower', extent=[0, n_bins*window, y0, y1])
        if idx is not None:
            _freq_ticks(axs[k].set_yticks, axs[k].set_yticklabels, idx)
        axs[k].set_title(title_base + (f' — {label}' if label else ''))
        axs[k].set_ylabel(FREQ_LABEL)
        plt.colorbar(im, ax=axs[k], label=cbar_label)
    axs[-1].set_xlabel('Time (s from start)')
    ax2 = axs[0].twiny(); ax2.set_xlim(axs[0].get_xlim())
    xt = np.linspace(0, n_bins*window, 7); ax2.set_xticks(xt)
    ax2.set_xticklabels([_fmt_marker(t0 + x) for x in xt], rotation=45, ha='left', fontsize=9)
    ax2.set_xlabel(TIME_LABEL)
    plt.tight_layout(); return fig

def _heatmap_groups(n, ants, slots, per_antenna):
    # Never average heterogeneous slots (different TX occasions) nor imbalanced antennas
    # (mean is dominated by the strong one and hides anti-correlated per-antenna structure).
    multi_slot = slots is not None and len(np.unique(slots)) > 1
    multi_ant  = ants is not None and len(np.unique(ants)) > 1
    slot_vals = sorted(np.unique(slots).tolist()) if multi_slot else [None]
    ant_vals  = sorted(np.unique(ants).tolist()) if (per_antenna and multi_ant) else [None]
    groups = []
    for s in slot_vals:
        for a in ant_vals:
            mask = np.ones(n, dtype=bool); label = []
            if s is not None: mask = mask & (slots == s); label.append(f'Slot {s}')
            if a is not None: mask = mask & (ants == a);  label.append(f'Ant {a}')
            groups.append((' · '.join(label) if label else None, mask))
    return groups

def plot_heatmap_mag_with_time(mags, rbs, frames, timestamps, ants=None, window=10.0, per_antenna=False, slots=None):
    t0 = float(np.nanmin(timestamps)); tsec = timestamps - t0
    n_bins = int(np.floor(float(tsec.max()) / window)) + 1; n_rb = int(rbs.max()) + 1
    groups = _heatmap_groups(len(mags), ants, slots, per_antenna)
    return _heatmap_facets(groups, mags, rbs, tsec, t0, window, n_rb, n_bins,
                           'viridis', U_MAG, f'Magnitude Heatmap: RB × {int(window)}s-bin')

def plot_heatmap_phase_with_time(phases, rbs, frames, timestamps, ants=None, window=10.0, per_antenna=False, slots=None):
    t0 = float(np.nanmin(timestamps)); tsec = timestamps - t0
    n_bins = int(np.floor(float(tsec.max()) / window)) + 1; n_rb = int(rbs.max()) + 1
    groups = _heatmap_groups(len(phases), ants, slots, per_antenna)
    return _heatmap_facets(groups, phases, rbs, tsec, t0, window, n_rb, n_bins,
                           'hsv', 'Phase (rad)', f'Phase Heatmap: RB × {int(window)}s-bin')

def plot_timeline(mags, phases, timestamps):
    if np.isnan(timestamps).all():
        fig, ax = plt.subplots(); ax.text(0.5, 0.5, 'No valid timestamps'); return fig
    t0 = float(np.nanmin(timestamps)); tsec = timestamps - t0
    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    s = _sub(len(mags))
    axes[0, 0].scatter(tsec[s], mags[s], alpha=0.2, s=5, color='steelblue')
    axes[0, 0].set_title(f'Magnitude vs Time (subsample {len(s):,})'); axes[0, 0].set_xlabel('Time (s from start)'); axes[0, 0].set_ylabel(U_MAG); axes[0, 0].grid(True, alpha=0.3)
    w = 10.0; n_bins = int(np.floor(tsec.max()/w)) + 1
    bidx = np.clip((tsec/w).astype(np.int64), 0, n_bins-1)
    g = pd.Series(mags).groupby(bidx)
    bc = (np.arange(n_bins) + 0.5) * w
    p50 = g.median().reindex(range(n_bins)).to_numpy()
    p05 = g.quantile(0.05).reindex(range(n_bins)).to_numpy()
    p95 = g.quantile(0.95).reindex(range(n_bins)).to_numpy()
    axes[0, 1].fill_between(bc, p05, p95, alpha=0.25, color='steelblue', label='p5–p95')
    axes[0, 1].plot(bc, p50, color='red', linewidth=2, label='median')
    axes[0, 1].set_title('Per-bin percentiles (10s)'); axes[0, 1].set_xlabel('Time (s from start)'); axes[0, 1].set_ylabel(U_MAG); axes[0, 1].legend(); axes[0, 1].grid(True, alpha=0.3)
    sp = _sub(len(phases), 10000)
    axes[1, 0].scatter(tsec[sp], np.rad2deg(phases[sp]), alpha=0.3, s=5, color='orange')
    axes[1, 0].set_title('Phase vs Time'); axes[1, 0].set_xlabel('Time (s from start)'); axes[1, 0].set_ylabel('Phase (°)'); axes[1, 0].grid(True, alpha=0.3)
    sig = pd.Series(p50).interpolate().bfill().ffill().to_numpy()
    sp_f = np.abs(np.fft.rfft(sig - np.nanmean(sig)))
    freqs = np.fft.rfftfreq(len(sig), d=w)
    axes[1, 1].semilogy(freqs, sp_f + 1e-9, color='steelblue')
    axes[1, 1].set_title('Spectrum of median (per 10s bin)'); axes[1, 1].set_xlabel('Frequency (Hz)'); axes[1, 1].set_ylabel('Power'); axes[1, 1].grid(True, alpha=0.3)
    plt.tight_layout(); return fig

def plot_multipath(mags, phases, rbs):
    n_rb = int(rbs.max()) + 1; x = np.arange(n_rb)
    mag_mean, mag_std, _ = _grp_stats(mags, rbs, n_rb)
    _, ph_std, _ = _grp_stats(phases, rbs, n_rb)             # phase std (rad) per RB
    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    axes[0, 0].bar(x, ph_std, edgecolor='black', alpha=0.7, color='orange')
    axes[0, 0].set_title('Phase Spread / RB'); axes[0, 0].set_xlabel(FREQ_LABEL); axes[0, 0].set_ylabel('Std (rad)'); axes[0, 0].grid(True, alpha=0.3, axis='y')
    axes[0, 1].plot(x, mag_mean, 'o-', linewidth=2, markersize=4, color='steelblue')
    axes[0, 1].fill_between(x, mag_mean - mag_std, mag_mean + mag_std, alpha=0.2, color='steelblue')
    axes[0, 1].set_title('Mean ± Std / RB (freq. selectivity)'); axes[0, 1].set_xlabel(FREQ_LABEL); axes[0, 1].set_ylabel(U_MAG); axes[0, 1].grid(True, alpha=0.3)
    axes[1, 0].axis('off'); axes[1, 0].text(0.5, 0.5, 'Multipath\nAnalysis', ha='center', va='center', fontsize=14, transform=axes[1, 0].transAxes)
    rms = np.sqrt(np.nanmean(ph_std**2))
    axes[1, 1].axis('off'); axes[1, 1].text(0.5, 0.5, f'RMS phase spread:\n{rms:.4f} rad', ha='center', va='center', fontsize=12, transform=axes[1, 1].transAxes)
    plt.tight_layout(); return fig

def plot_mimo(mags, slots, ants, ports, stats):
    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    sl = stats['slot_list']
    box = []
    for s in sl:
        d = mags[slots == s]
        box.append(d[_sub(len(d))] if len(d) else np.array([np.nan]))
    bp = axes[0, 0].boxplot(box, tick_labels=[f'Slot {s}' for s in sl], patch_artist=True)
    for p in bp['boxes']: p.set_facecolor('steelblue')
    axes[0, 0].set_title('Per Slot'); axes[0, 0].set_ylabel(U_MAG); axes[0, 0].grid(True, alpha=0.3, axis='y')
    al = stats['ant_list']
    am = [np.mean(mags[ants == a]) if np.any(ants == a) else np.nan for a in al]
    axes[0, 1].bar(range(len(al)), am, edgecolor='black', alpha=0.7, color='orange')
    axes[0, 1].set_xticks(range(len(al))); axes[0, 1].set_xticklabels([f'Ant {a}' for a in al])
    axes[0, 1].set_title('Per Antenna'); axes[0, 1].set_ylabel(U_MAG); axes[0, 1].grid(True, alpha=0.3, axis='y')
    pl = stats['port_list']
    pm = [np.mean(mags[ports == p]) if np.any(ports == p) else np.nan for p in pl]
    axes[1, 0].bar(range(len(pl)), pm, edgecolor='black', alpha=0.7, color='green')
    axes[1, 0].set_xticks(range(len(pl))); axes[1, 0].set_xticklabels([f'Port {p}' for p in pl])
    axes[1, 0].set_title('Per Port'); axes[1, 0].set_ylabel(U_MAG); axes[1, 0].grid(True, alpha=0.3, axis='y')
    axes[1, 1].axis('off')
    for yy, txt in zip([0.95,0.85,0.75,0.65,0.55],
                       ['MIMO Summary', f'Total: {len(mags):,} records', f'Mean: {np.mean(mags):.1f} a.u.',
                        f'Std: {np.std(mags):.1f} a.u.', f'Min/Max: {np.min(mags):.1f} / {np.max(mags):.1f} a.u.']):
        axes[1, 1].text(0.05, yy, txt, fontsize=(12 if yy==0.95 else 10), weight=('bold' if yy==0.95 else 'normal'), transform=axes[1, 1].transAxes, va='top')
    plt.tight_layout(); return fig

def plot_slot_signal_quality(mags, slots, stats):
    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    us = sorted(np.unique(slots).tolist())
    data = [mags[slots == s] for s in us]
    vio = [d[_sub(len(d), 20000)] for d in data]
    axes[0, 0].violinplot(vio, positions=range(len(us)), showmeans=True, showmedians=True)
    axes[0, 0].set_xticks(range(len(us))); axes[0, 0].set_xticklabels([f'Slot {s}' for s in us])
    axes[0, 0].set_title('Magnitude Distribution (Violin)'); axes[0, 0].set_ylabel(U_MAG); axes[0, 0].grid(True, alpha=0.3, axis='y')
    cv = [np.std(d)/(np.mean(d)+1e-6) for d in data]                 # std/mean = CV (dimensionless)
    axes[0, 1].bar(range(len(us)), cv, color='orange', edgecolor='black', alpha=0.7)
    axes[0, 1].set_xticks(range(len(us))); axes[0, 1].set_xticklabels([f'Slot {s}' for s in us])
    axes[0, 1].set_title('Variability (Std/Mean)'); axes[0, 1].set_ylabel('Std/Mean (CV, dimensionless)'); axes[0, 1].grid(True, alpha=0.3, axis='y')
    papr = [np.max(d)/(np.mean(d)+1e-6) for d in data]
    axes[1, 0].bar(range(len(us)), papr, color='red', edgecolor='black', alpha=0.7)
    axes[1, 0].set_xticks(range(len(us))); axes[1, 0].set_xticklabels([f'Slot {s}' for s in us])
    axes[1, 0].set_title('PAPR (Peak-to-Average)'); axes[1, 0].set_ylabel('Max/Mean (dimensionless)'); axes[1, 0].grid(True, alpha=0.3, axis='y')
    for s, d in zip(us, data):
        c, e = np.histogram(d, bins=512); axes[1, 1].plot(e[1:], np.cumsum(c)/c.sum(), linewidth=2, label=f'Slot {s}', alpha=0.7)
    axes[1, 1].set_title('CDF'); axes[1, 1].set_xlabel(U_MAG); axes[1, 1].set_ylabel('Probability'); axes[1, 1].legend(); axes[1, 1].grid(True, alpha=0.3)
    plt.tight_layout(); return fig

def plot_slot_temporal_stability(mags, slots, frames, timestamps, window=10.0):
    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    us = sorted(np.unique(slots).tolist())
    t0 = float(np.nanmin(timestamps)); tsec = timestamps - t0
    n_bins = int(np.floor(tsec.max()/window)) + 1
    bidx = np.clip((tsec/window).astype(np.int64), 0, n_bins-1)
    bc = (np.arange(n_bins) + 0.5) * window
    dfb = pd.DataFrame({'slot': slots, 'bin': bidx, 'm': mags})
    gmean = dfb.groupby(['slot', 'bin'])['m'].mean()
    gstd  = dfb.groupby(['slot', 'bin'])['m'].std(ddof=0)
    lvl0_mean = gmean.index.get_level_values(0)
    lvl0_std = gstd.index.get_level_values(0)
    means_by_slot = {}
    for s in us:
        mean_s = gmean.loc[s].reindex(range(n_bins)).to_numpy() if s in lvl0_mean else np.full(n_bins, np.nan)
        means_by_slot[s] = mean_s
        axes[0, 0].plot(bc, mean_s, 'o-', linewidth=2, markersize=2, label=f'Slot {s}', alpha=0.7)
    axes[0, 0].set_title('Mean Magnitude Evolution'); axes[0, 0].set_xlabel('Time (s from start)'); axes[0, 0].set_ylabel(U_MAG); axes[0, 0].legend(); axes[0, 0].grid(True, alpha=0.3)
    add_time_axis(axes[0, 0], timestamps)
    for s in us:
        std_s = gstd.loc[s].reindex(range(n_bins)).to_numpy() if s in lvl0_std else np.full(n_bins, np.nan)
        axes[0, 1].plot(bc, std_s, 'o-', linewidth=2, markersize=2, label=f'Slot {s}', alpha=0.7)   # was Variance -> Std
    axes[0, 1].set_title('Std Dev Evolution'); axes[0, 1].set_xlabel('Time (s from start)'); axes[0, 1].set_ylabel(U_STD); axes[0, 1].legend(); axes[0, 1].grid(True, alpha=0.3)
    add_time_axis(axes[0, 1], timestamps)
    for s in us:
        mean_s = means_by_slot[s]; valid = ~np.isnan(mean_s)
        if valid.sum() >= 3:
            thirds = np.array_split(mean_s[valid], 3)
            axes[1, 0].plot(['Early','Middle','Late'], [np.mean(t) for t in thirds], 'o-', linewidth=2, markersize=8, label=f'Slot {s}')
    axes[1, 0].set_title('Signal Level by Time Period'); axes[1, 0].set_ylabel(U_MAG); axes[1, 0].legend(); axes[1, 0].grid(True, alpha=0.3)
    cvs = [np.nanstd(means_by_slot[s]) / (np.nanmean(means_by_slot[s]) + 1e-6) for s in us]
    axes[1, 1].bar(range(len(us)), cvs, color='green', edgecolor='black', alpha=0.7)
    axes[1, 1].set_xticks(range(len(us))); axes[1, 1].set_xticklabels([f'Slot {s}' for s in us])
    axes[1, 1].set_title('Temporal Stability (CV of bin-means)'); axes[1, 1].set_ylabel('CV (dimensionless)'); axes[1, 1].grid(True, alpha=0.3, axis='y')
    plt.tight_layout(); return fig

def plot_slot_rb_pattern(mags, slots, rbs):
    us = sorted(np.unique(slots).tolist())
    n_rb = int(rbs.max()) + 1
    slot_pos = {s: i for i, s in enumerate(us)}
    sidx = np.array([slot_pos[s] for s in slots])
    flat = sidx * n_rb + rbs.astype(np.int64)
    s = np.bincount(flat, weights=mags, minlength=len(us)*n_rb)[:len(us)*n_rb]
    c = np.bincount(flat,                minlength=len(us)*n_rb)[:len(us)*n_rb]
    with np.errstate(invalid='ignore', divide='ignore'):
        grid = (s/c).reshape(len(us), n_rb)
    grid[(c.reshape(len(us), n_rb)) == 0] = np.nan
    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    grid_img, idx = _compact_freq(grid, 1)
    im = axes[0, 0].imshow(grid_img, aspect='auto', cmap='viridis', origin='lower')
    if idx is not None:
        _freq_ticks(axes[0, 0].set_xticks, axes[0, 0].set_xticklabels, idx)
    axes[0, 0].set_yticks(range(len(us))); axes[0, 0].set_yticklabels([f'Slot {ss}' for ss in us])
    axes[0, 0].set_xlabel(FREQ_LABEL); axes[0, 0].set_title('Magnitude Pattern: Slot × RB')
    plt.colorbar(im, ax=axes[0, 0], label=U_MAG)
    x = np.arange(n_rb)
    means_all = {}
    for ss in us:
        mean_s, std_s, _ = _grp_stats(mags[slots == ss], rbs[slots == ss], n_rb)
        means_all[ss] = (mean_s, std_s)
        axes[0, 1].plot(x, mean_s, 'o-', linewidth=1, markersize=3, label=f'Slot {ss}', alpha=0.7)
    axes[0, 1].set_title('Mean Magnitude per RB'); axes[0, 1].set_xlabel(FREQ_LABEL); axes[0, 1].set_ylabel(U_MAG); axes[0, 1].legend(); axes[0, 1].grid(True, alpha=0.3)
    dead_thr = np.percentile(mags, 5)
    for ss in us:
        mean_s = means_all[ss][0]
        dead = x[np.nan_to_num(mean_s, nan=np.inf) <= dead_thr]
        if len(dead): axes[1, 0].scatter([ss]*len(dead), dead, s=40, alpha=0.7, label=f'Slot {ss}')
    axes[1, 0].set_xlabel('Slot'); axes[1, 0].set_ylabel(FREQ_LABEL); axes[1, 0].set_title(f'Dead/Weak RBs (≤ p5 = {dead_thr:.1f})'); axes[1, 0].grid(True, alpha=0.3)
    for ss in us:
        axes[1, 1].plot(x, means_all[ss][1], 'o-', linewidth=1, markersize=3, label=f'Slot {ss}', alpha=0.7)
    axes[1, 1].set_title('RB Std Dev (noise)'); axes[1, 1].set_xlabel(FREQ_LABEL); axes[1, 1].set_ylabel(U_STD); axes[1, 1].legend(); axes[1, 1].grid(True, alpha=0.3)
    plt.tight_layout(); return fig

def plot_antenna_comparison_diag(mags, ants):
    fig, axes = plt.subplots(1, 2, figsize=(14, 6))
    ua = sorted(np.unique(ants).tolist())
    data = [mags[ants == a] for a in ua]
    bp = axes[0].boxplot([d[_sub(len(d))] for d in data], tick_labels=[f'Ant {a}' for a in ua], patch_artist=True)
    for p in bp['boxes']: p.set_facecolor('orange')
    axes[0].set_title('Magnitude by RX Antenna'); axes[0].set_ylabel(U_MAG); axes[0].grid(True, alpha=0.3, axis='y')
    if len(ua) >= 2:
        a0, a1 = data[0][_sub(len(data[0]),100000)], data[1][_sub(len(data[1]),100000)]
        _, pval = mannwhitneyu(a0, a1)
        axes[1].hist(data[0][_sub(len(data[0]))], bins=50, alpha=0.5, label=f'Ant {ua[0]}', color='blue')
        axes[1].hist(data[1][_sub(len(data[1]))], bins=50, alpha=0.5, label=f'Ant {ua[1]}', color='orange')
        axes[1].set_title(f'Distribution (Mann-Whitney p={pval:.4f})'); axes[1].set_xlabel(U_MAG); axes[1].set_ylabel('Count'); axes[1].legend(); axes[1].grid(True, alpha=0.3)
    plt.tight_layout(); return fig

def plot_rb_noise_profile(mags, rbs, ants):
    n_rb = int(rbs.max()) + 1; x = np.arange(n_rb)
    mean, std, _ = _grp_stats(mags, rbs, n_rb)
    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    axes[0, 0].plot(x, mean, 'o-', linewidth=1, markersize=4, color='steelblue')
    axes[0, 0].axhline(np.nanmean(mean), color='r', linestyle='--', label='Mean')
    axes[0, 0].set_title('Mean Magnitude per RB'); axes[0, 0].set_xlabel(FREQ_LABEL); axes[0, 0].set_ylabel(U_MAG); axes[0, 0].legend(); axes[0, 0].grid(True, alpha=0.3)
    axes[0, 1].plot(x, std, 'o-', linewidth=1, markersize=4, color='orange')
    axes[0, 1].axhline(np.nanmean(std), color='r', linestyle='--', label='Mean')
    thr = np.nanmean(std) + 2*np.nanstd(std)
    axes[0, 1].axhline(thr, color='red', linestyle=':', label='Anomaly thr')
    noisy = x[np.nan_to_num(std) > thr]
    axes[0, 1].scatter(noisy, std[noisy], color='red', s=100, marker='x', label=f'Anomalies ({len(noisy)})')
    axes[0, 1].set_title('Std Dev per RB (noise)'); axes[0, 1].set_xlabel(FREQ_LABEL); axes[0, 1].set_ylabel(U_STD); axes[0, 1].legend(); axes[0, 1].grid(True, alpha=0.3)
    for a in sorted(np.unique(ants).tolist()):
        mk = ants == a
        mean_a, _, _ = _grp_stats(mags[mk], rbs[mk], n_rb)
        axes[1, 0].plot(x, mean_a, 'o-', linewidth=1, markersize=3, label=f'Ant {a}', alpha=0.7)
    axes[1, 0].set_title('Mean per RB (per Antenna)'); axes[1, 0].set_xlabel(FREQ_LABEL); axes[1, 0].set_ylabel(U_MAG); axes[1, 0].legend(); axes[1, 0].grid(True, alpha=0.3)
    ratio = std / (mean + 1e-6)
    axes[1, 1].plot(x, ratio, 'o-', linewidth=1, markersize=4, color='red')
    axes[1, 1].axhline(np.nanmean(ratio), color='blue', linestyle='--', label='Mean')
    axes[1, 1].set_title('Noise Ratio (Std/Mean) per RB'); axes[1, 1].set_xlabel(FREQ_LABEL); axes[1, 1].set_ylabel('Std/Mean (dimensionless)'); axes[1, 1].legend(); axes[1, 1].grid(True, alpha=0.3)
    plt.tight_layout(); return fig

def plot_time_anomalies(mags, timestamps):
    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    t0 = float(np.nanmin(timestamps)); tsec = timestamps - t0
    s = _sub(len(mags))
    axes[0, 0].scatter(tsec[s], mags[s], alpha=0.2, s=5, color='steelblue')
    axes[0, 0].set_title(f'Magnitude vs Time (subsample {len(s):,})'); axes[0, 0].set_xlabel('Time (s from start)'); axes[0, 0].set_ylabel(U_MAG); axes[0, 0].grid(True, alpha=0.3)
    w = 10.0; n_bins = int(np.floor(tsec.max()/w)) + 1
    bidx = np.clip((tsec/w).astype(np.int64), 0, n_bins-1)
    bmean, bstd, _ = _grp_stats(mags, bidx, n_bins)
    bc = (np.arange(n_bins)+0.5)*w
    axes[0, 1].plot(bc, bmean, color='blue', linewidth=1, label='Mean')
    axes[0, 1].fill_between(bc, bmean-bstd, bmean+bstd, alpha=0.2, color='blue')
    axes[0, 1].set_title('Per-bin Mean ± Std (10s)'); axes[0, 1].set_xlabel('Time (s from start)'); axes[0, 1].set_ylabel(U_MAG); axes[0, 1].legend(); axes[0, 1].grid(True, alpha=0.3)
    q1, q3 = np.percentile(mags, [25, 75]); iqr = q3 - q1
    out = (mags < q1 - 3*iqr) | (mags > q3 + 3*iqr)
    axes[1, 0].scatter(tsec[s], mags[s], alpha=0.1, s=5, color='gray', label='Normal')
    os_ = np.flatnonzero(out)
    if len(os_): os_ = os_[_sub(len(os_), 5000)]
    axes[1, 0].scatter(tsec[os_], mags[os_], alpha=0.5, s=20, color='red', label=f'Outliers ({int(out.sum())})')
    axes[1, 0].set_title('Outlier Detection (IQR×3)'); axes[1, 0].set_xlabel('Time (s from start)'); axes[1, 0].set_ylabel(U_MAG); axes[1, 0].legend(); axes[1, 0].grid(True, alpha=0.3)
    c, e = np.histogram(mags, bins=min(120, len(mags)//1000+10))
    axes[1, 1].bar((e[:-1]+e[1:])/2, c, width=(e[1]-e[0]), color='steelblue', edgecolor='black', alpha=0.7)
    axes[1, 1].axvline(np.mean(mags), color='r', linestyle='--', linewidth=2, label=f'Mean={np.mean(mags):.1f}')
    axes[1, 1].axvline(np.median(mags), color='g', linestyle='--', linewidth=2, label=f'Median={np.median(mags):.1f}')
    axes[1, 1].set_title('Distribution'); axes[1, 1].set_xlabel(U_MAG); axes[1, 1].set_ylabel('Count'); axes[1, 1].legend(); axes[1, 1].grid(True, alpha=0.3)
    plt.tight_layout(); return fig

def plot_phase_analysis(phases, mags):
    fig, axes = plt.subplots(2, 2, figsize=(14, 10))
    axes[0, 0].hist(np.rad2deg(phases[_sub(len(phases), 500000)]), bins=120, edgecolor='black', alpha=0.7, color='orange')
    axes[0, 0].set_title('Phase Distribution'); axes[0, 0].set_xlabel('Phase (°)'); axes[0, 0].set_ylabel('Count'); axes[0, 0].grid(True, alpha=0.3)
    s = _sub(len(phases), 10000)
    axes[0, 1].scatter(mags[s], np.rad2deg(phases[s]), alpha=0.3, s=10, color='orange')
    axes[0, 1].set_title('Phase vs Magnitude'); axes[0, 1].set_xlabel(U_MAG); axes[0, 1].set_ylabel('Phase (°)'); axes[0, 1].grid(True, alpha=0.3)
    R = np.abs(np.mean(np.exp(1j*phases)))                          # mean resultant length
    circ_std = np.sqrt(-2*np.log(max(R, 1e-12)))                    # circular standard deviation (rad)
    axes[1, 0].axis('off')
    axes[1, 0].text(0.1, 0.7, 'Phase Quality', fontsize=14, weight='bold', transform=axes[1, 0].transAxes)
    axes[1, 0].text(0.1, 0.5, f'Circ. Std: {circ_std:.4f} rad', fontsize=12, transform=axes[1, 0].transAxes)
    axes[1, 0].text(0.1, 0.3, f'Mean resultant R: {R:.4f}', fontsize=12, transform=axes[1, 0].transAxes)
    u = phases[_sub(len(phases), 5000)]
    axes[1, 1].scatter(np.cos(u), np.sin(u), alpha=0.1, s=5)
    axes[1, 1].add_patch(plt.Circle((0, 0), 1, fill=False, color='r', linestyle='--'))
    axes[1, 1].set_xlim(-1.5, 1.5); axes[1, 1].set_ylim(-1.5, 1.5); axes[1, 1].set_aspect('equal')
    axes[1, 1].set_title('Phase Space (unit circle)'); axes[1, 1].grid(True, alpha=0.3)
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
st.markdown("# 📊 CSI Visualizer v8.8")
st.markdown("**Vectorized · adaptive · time-binned heatmaps · std-based · per-slot+per-antenna heatmaps · formulas + analysis (EN)**")

st.sidebar.header("⚙️ Configuration")
scs_mu = st.sidebar.selectbox("Numerology (µ)", [0, 1, 2, 3], format_func=lambda x: f"{Numerology.SCS_MAP[x]} kHz", index=1)
hm_window = st.sidebar.slider("Heatmap time-bin (s)", 1, 60, 10, 1)
hm_per_ant = st.sidebar.checkbox("Heatmaps per antenna (else mean over antennas)", value=True)
st.sidebar.divider()
st.sidebar.header("📐 Guard-band correction")
st.sidebar.caption("CSI v3 logger reads the DC-centred SRS buffer without the FFT/2 - 6·N_RB offset. "
                   "Set the gNB FFT size and carrier N_RB to correct (0 = no correction). "
                   "E.g. rfsim/b210 (-E): 1536 / 106, n3xx: 2048 / 106, aw2s: 2048 / 133.")
gb_fft = st.sidebar.number_input("FFT size (ofdm_symbol_size)", min_value=0, max_value=8192, value=0, step=128)
gb_nrb = st.sidebar.number_input("Carrier N_RB", min_value=0, max_value=275, value=0, step=1)
_gb_placeholder = st.sidebar.empty()
st.sidebar.divider()

TAB_NAMES = ["📋 Summary","📈 Distribution","📊 Per-RB","🔥 Heatmap Mag","⏱️ Timeline","🔍 Phase Heat",
    "📡 Multipath","🎯 MIMO","🎯 Slot Quality","⏱️ Slot Temporal","📍 Slot RB",
    "📡 Antenna Diag","🔍 RB Noise","⏱️ Time Anomalies","🌀 Phase Analysis"]
_args = _cli_args()
if _args.tz:
    from zoneinfo import ZoneInfo
    DISPLAY_TZ = ZoneInfo(_args.tz)
st.sidebar.header("📡 Source")
LIVE = st.sidebar.radio("Source", ["Upload file", "Live file"], index=1 if _args.live else 0,
                        horizontal=True) == "Live file"
if LIVE:
    live_path = st.sidebar.text_input("CSV being written (path on this host)", value=_args.live)
    live_window = st.sidebar.slider("Window (s)", 10, 900, min(max(_args.window, 10), 900), 10)
    live_refresh = st.sidebar.slider("Refresh (s)", 2, 60, min(max(_args.refresh, 2), 60), 1)
    live_auto = st.sidebar.checkbox("Auto-refresh", value=True)
    live_views = st.sidebar.multiselect("Views", TAB_NAMES, default=["🔥 Heatmap Mag", "⏱️ Timeline"],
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

c = st.columns(5)
c[0].metric("Records", f"{stats['total_records']:,}")
c[1].metric("UEs", stats['num_ues'])
c[2].metric("Duration", f"{stats['duration']:.1f}s")
c[3].metric("Antennas", len(stats['ant_list']))
c[4].metric("Slots", len(stats['slot_list']))

st.sidebar.header("🎛️ Filters")
rntis_list = [f"0x{r:04x}" for r in stats['rnti_list']]
rntis_selected = st.sidebar.multiselect("UE (RNTI)", rntis_list, default=[rntis_list[0]] if rntis_list else [])
rntis_int = [int(r, 16) for r in rntis_selected] if rntis_selected else stats['rnti_list']
slots_list = [f"Slot {s}" for s in stats['slot_list']]
slots_selected = st.sidebar.multiselect("Slots", slots_list, default=slots_list)
slots_int = [int(s.split()[1]) for s in slots_selected] if slots_selected else stats['slot_list']
ants_list = [f"Ant {a}" for a in stats['ant_list']]
ants_selected = st.sidebar.multiselect("RX Antennas", ants_list, default=ants_list)
ants_int = [int(a.split()[1]) for a in ants_selected] if ants_selected else stats['ant_list']
ports_list = [f"Port {p}" for p in stats['port_list']]
ports_selected = st.sidebar.multiselect("TX Ports", ports_list, default=ports_list)
ports_int = [int(p.split()[1]) for p in ports_selected] if ports_selected else stats['port_list']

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

mask = rb_keep & (np.isin(parsed_data['rbtis'], rntis_int) & np.isin(parsed_data['slots'], slots_int)
        & np.isin(parsed_data['ants'], ants_int) & np.isin(parsed_data['ports'], ports_int))

mags_f = parsed_data['mags'][mask];   phases_f = parsed_data['phases'][mask]
slots_f = parsed_data['slots'][mask]; ants_f = parsed_data['ants'][mask]
rbs_f = rbs_all[mask];     frames_f = parsed_data['frames'][mask]
ts_f = parsed_data['timestamps'][mask]; ports_f = parsed_data['ports'][mask]
st.sidebar.metric("Filtered", f"{len(mags_f):,}")

gap_threshold = st.sidebar.slider("Gap threshold (s)", 0.1, 10.0, 1.0, 0.1)
gaps = detect_gaps(ts_f, gap_threshold)
# Plain if/else: a bare conditional expression is echoed on the page by Streamlit "magic"
if gaps:
    st.sidebar.warning(f"⚠️ {len(gaps)} gaps")
else:
    st.sidebar.success("✅ No gaps")
if len(mags_f) == 0:
    st.error("No data matches filters"); st.stop()

# Live mode: only the selected views are computed (all tabs are rendered at every rerun)
_shown = [i for i, n in enumerate(TAB_NAMES) if not LIVE or n in live_views]
if not _shown:
    st.info("Select at least one view in the sidebar"); st.stop()
tabs = dict(zip(_shown, st.tabs([TAB_NAMES[i] for i in _shown])))

if 0 in tabs:
    with tabs[0]:
        st.subheader("📋 Data Summary")
        st.write(f"**Format:** {'6-col (1 ant/port)' if len(stats['ant_list'])==1 else '8-col (multi)'}"
                 f" · granularity {_meta.get('granularity', 'rb')} · frequency axis: {FREQ_LABEL}")
        st.write(f"**Records (filtered):** {len(mags_f):,}")
        st.write(f"**Magnitude:** {np.mean(mags_f):.2f} ± {np.std(mags_f):.2f} a.u. (zeros kept)")
        _fx(r"|H_i| = \sqrt{I_i^{\,2} + Q_i^{\,2}} \qquad \varphi_i = \operatorname{atan2}(Q_i,\ I_i)",
            note="Raw complex CSI (I,Q) -> linear magnitude (arbitrary units) and phase (rad). "
                 "Zeros (real=imag=0) kept. Leading all-zero RBs = guard band read by the logger (index offset bug) unless the guard-band correction is set.",
            analysis="**Purpose.** Entry view: amplitude |H| (link quality per subcarrier) and phase of the estimated channel. Leading all-zero RBs = guard band read by the logger (index offset bug) unless the guard-band correction is set.\n\n**Anomalies / health.** Check that the record count, duration and % of zeros match the expected scenario. A collapsing mean magnitude or an unexpected % of zeros points to a link, RF-gain or allocation problem.")
if 1 in tabs:
    with tabs[1]:
        show_fig(plot_distribution, mags_f)
        _fx(r"\mathrm{CDF}(x) = \frac{1}{N}\sum_{i=1}^{N}\mathbf{1}\!\left[\,|H_i| \le x\,\right]",
            r"\hat f(x) = \frac{1}{N h}\sum_{i=1}^{N} K\!\left(\frac{x-|H_i|}{h}\right) \quad (\text{KDE, Gaussian kernel})",
            note="Histogram, CDF (cumulative), boxplot (quartiles) and density + KDE of the magnitude.",
            analysis="**Purpose.** Statistical shape of |H| over the whole run. A spike at 0 = guard band read by the logger (index offset bug) unless the guard-band correction is set; the main lobe = measured RBs. Mean < median reflects the pull from the zeros.\n\n**Anomalies / health.** Healthy channel = a clean, tight active lobe. A pronounced low tail = deep fades; a lobe that widens or shifts = changing conditions (cross-check with the Timeline). On the CDF, the initial plateau = fraction of zero values.")
if 2 in tabs:
    with tabs[2]:
        show_fig(plot_per_rb, mags_f, rbs_f)
        _fx(r"\mu_r = \frac{1}{N_r}\sum_{i\in r} |H_i| \qquad \sigma_r = \sqrt{\frac{1}{N_r}\sum_{i\in r}\bigl(|H_i|-\mu_r\bigr)^2}",
            r"\text{Range}_r = \bigl[\min_{i\in r}|H_i|,\ \max_{i\in r}|H_i|\bigr]",
            note="Mean / std / range per RB (frequency selectivity). Zeros included.",
            analysis="**Purpose.** Channel frequency selectivity: mu_r is the frequency response, sigma_r the stability of each sub-band. Basis for understanding why some RBs carry throughput better.\n\n**Anomalies / health.** A fairly flat response = weakly selective channel (favourable). Localized dips in mu_r = frequency-fading notches; a high sigma_r on specific RBs = narrowband noise/interference. Leading RBs constantly at 0 = guard band read by the logger (index offset bug) unless the guard-band correction is set.")
if 3 in tabs:
    with tabs[3]:
        show_fig(plot_heatmap_mag_with_time, mags_f, rbs_f, frames_f, ts_f, ants_f, hm_window, hm_per_ant, slots=slots_f)
        _fx(r"b(t) = \left\lfloor t / W \right\rfloor \quad (W = \text{window, s})",
            r"G(r,b) = \frac{1}{N_{r,b}}\!\!\sum_{\substack{i:\,rb_i=r\\ b(t_i)=b}}\!\! |H_i| \;,\qquad G(r,b)=\mathrm{NaN}\ \text{if}\ N_{r,b}=0",
            note="Mean per cell (RB x time-bin), faceted per slot and per antenna. Slots are distinct TX "
                 "occasions and antennas can be very imbalanced; averaging either together makes the per-bin "
                 "mean wobble (spurious vertical bands that are really anti-correlated per-antenna power). Time-binning avoids frame resets.",
            analysis="**Purpose.** The key view: joint frequency x time evolution of the channel, one panel per slot. Horizontal bands = frequency structure; variations along time = mobility / environment change. Ideal to tie a performance drop to a precise instant.\n\n**Anomalies / health.** Stable channel = regular colours over time within a panel. A sharp vertical break = regime change (handover, UE repositioning); dark columns = signal loss / measurement gap; a dead RB line = failing sub-band. NB: periodic vertical stripes that appear only when several slots are mixed are an aggregation artifact, not a channel effect — that is why the heatmap is split per slot.")
if 4 in tabs:
    with tabs[4]:
        show_fig(plot_timeline, mags_f, phases_f, ts_f)
        _fx(r"p_q(b) = Q_q\bigl\{\,|H_i| : b(t_i)=b\,\bigr\}, \quad q\in\{5,50,95\}",
            r"S(f) = \bigl|\,\mathcal{F}\{\,p_{50}(b) - \overline{p_{50}}\,\}\,\bigr|",
            note="Per-bin (10 s) percentile bands + spectrum of the median (uniform 10 s sampling -> correct Hz axis).",
            analysis="**Purpose.** Overall temporal stability and periodicities. The p5-p95 bands = instantaneous spread; the spectrum of the median reveals cycles (mobility, antenna rotation, periodic interference).\n\n**Anomalies / health.** Tight bands and a flat median = stable channel. Widening bands or median jumps = instability; a sharp spectral peak = a periodic source (interference, traffic cycle) to investigate.")
if 5 in tabs:
    with tabs[5]:
        show_fig(plot_heatmap_phase_with_time, phases_f, rbs_f, frames_f, ts_f, ants_f, hm_window, hm_per_ant, slots=slots_f)
        _fx(r"G_\varphi(r,b) = \frac{1}{N_{r,b}}\!\!\sum_{\substack{i:\,rb_i=r\\ b(t_i)=b}}\!\! \varphi_i",
            note="Arithmetic mean of the phase per RB x bin cell, faceted per slot. WARNING: phase is circular; "
                 "the arithmetic mean is only valid for small dispersions.",
            analysis="**Purpose.** Phase structure in frequency x time (one panel per slot): informs on timing/delay and channel coherence.\n\n**Anomalies / health.** Phase rotating quickly over time = frequency error (CFO) or strong mobility; discontinuities = sync losses. WARNING: interpret with care (arithmetic mean of a circular quantity) and remember zero-valued RBs sit at phase 0.")
if 6 in tabs:
    with tabs[6]:
        show_fig(plot_multipath, mags_f, phases_f, rbs_f)
        _fx(r"\sigma^{\varphi}_r = \operatorname{std}\bigl\{\varphi_i : rb_i = r\bigr\} \ \text{(rad)}",
            r"\text{RMS}_\varphi = \sqrt{\frac{1}{N_{rb}}\sum_r \bigl(\sigma^{\varphi}_r\bigr)^2}",
            note="Per-RB phase spread and global RMS (indicator of delay spread / coherence).",
            analysis="**Purpose.** Per-RB phase dispersion approximates delay spread / coherence bandwidth. Low dispersion = weakly dispersive channel (near-LOS); high = rich multipath -> reduced frequency coherence.\n\n**Anomalies / health.** A sudden rise of the spread or RMS = onset of reflections/multipath (can explain an MCS drop). Very uneven dispersion between neighbouring RBs = selective interference.")
if 7 in tabs:
    with tabs[7]:
        show_fig(plot_mimo, mags_f, slots_f, ants_f, ports_f, stats)
        _fx(r"\mu_g = \frac{1}{N_g}\sum_{i\in g} |H_i|, \qquad g \in \{\text{slot},\ \text{antenna},\ \text{port}\}",
            note="Mean magnitude per slot (boxplot), per RX antenna and per TX port.",
            analysis="**Purpose.** Branch comparison: balance across slots, RX antennas and TX ports. In multi-antenna, lets you check the symmetry of the RF chains.\n\n**Anomalies / health.** Antennas/ports at comparable levels = balanced chains. One clearly weaker antenna/port = RF imbalance, cabling, or mis-set gain; an atypical slot = scheduling/allocation issue.")
if 8 in tabs:
    with tabs[8]:
        show_fig(plot_slot_signal_quality, mags_f, slots_f, stats)
        _fx(r"\mathrm{CV} = \frac{\sigma}{\mu} \qquad \mathrm{PAPR} = \frac{\max_i |H_i|}{\mu}",
            note="Distribution (violin), variability CV = sigma/mu (dimensionless), PAPR and CDF per slot.",
            analysis="**Purpose.** Per-slot quality: CV measures relative stability, PAPR the dynamics, the CDF the spread. Useful to compare slots carrying different UEs/flows.\n\n**Anomalies / health.** Low CV and similar distributions = homogeneous, stable slots. A high CV on a slot = instability (interference, scheduling); an abnormal PAPR or a shifted CDF = behaviour to isolate.")
if 9 in tabs:
    with tabs[9]:
        show_fig(plot_slot_temporal_stability, mags_f, slots_f, frames_f, ts_f, hm_window)
        _fx(r"\mu_{s,b} = \frac{1}{N_{s,b}}\!\!\sum_{\substack{i:\,slot=s\\ b(t_i)=b}}\!\! |H_i|, \qquad \sigma_{s,b} = \sqrt{\tfrac{1}{N_{s,b}}\!\sum (|H_i|-\mu_{s,b})^2}",
            r"\mathrm{CV}_s = \frac{\operatorname{nanstd}_b\!\left(\mu_{s,b}\right)}{\operatorname{nanmean}_b\!\left(\mu_{s,b}\right)}",
            note="Per (slot, 10 s bin): mean and standard deviation - zeros kept. An empty bin -> NaN, "
                 "so it does NOT influence the other bins or the CV (nan-aware aggregation).",
            analysis="**Purpose.** Per-slot temporal stability (mu, sigma per bin; CV of bin-means). This is the direct link to throughput/BLER: a slot whose mu drops or whose CV rises explains a degradation at a given instant.\n\n**Anomalies / health.** Flat curves and low CV = stable slot. A mu drop, a sigma spike or a high CV = an event to correlate with the logs. Gaps (empty bins) indicate partial slot coverage, without biasing the stats.")
if 10 in tabs:
    with tabs[10]:
        show_fig(plot_slot_rb_pattern, mags_f, slots_f, rbs_f)
        _fx(r"G(s,r) = \frac{1}{N_{s,r}}\!\!\sum_{\substack{i:\,slot=s\\ rb_i=r}}\!\! |H_i|",
            r"\text{dead RB}: \ \mu_{s,r} \le Q_5\bigl\{|H|\bigr\}",
            note="Magnitude pattern Slot x RB, mean/std per RB, and dead/weak RBs (<= 5th percentile).",
            analysis="**Purpose.** Slot x RB magnitude pattern: crosses frequency structure with slot. Reveals which RBs carry signal per slot and detects dead RBs.\n\n**Anomalies / health.** An RB pattern consistent across slots = stable allocation. Unexpected dead RBs (<= p5) or a high std on some RBs = degraded/noisy sub-bands to watch.")
if 11 in tabs:
    with tabs[11]:
        if len(np.unique(ants_f)) > 1:
            show_fig(plot_antenna_comparison_diag, mags_f, ants_f)
            _fx(r"U = \sum_{i}\sum_{j} S(x_i, y_j),\quad S=\begin{cases}1 & x_i>y_j\\ \tfrac12 & x_i=y_j\\ 0 & x_i<y_j\end{cases}",
                note="Mann-Whitney U test between two antennas (distribution equality); p-value shown.",
                analysis="**Purpose.** Statistical test (Mann-Whitney U) of distribution equality between two antennas: quantifies diversity or an imbalance.\n\n**Anomalies / health.** p >= 0.05 = statistically equivalent antennas (healthy diversity). Very low p + separated medians = one systematically weaker branch (RF/antenna fault) to fix.")
        else:
            st.info("Only one antenna in filtered data")
if 12 in tabs:
    with tabs[12]:
        show_fig(plot_rb_noise_profile, mags_f, rbs_f, ants_f)
        _fx(r"\text{ratio}_r = \frac{\sigma_r}{\mu_r} \qquad \text{anomaly threshold} = \overline{\sigma_r} + 2\,\operatorname{std}_r(\sigma_r)",
            note="Per-RB standard deviation (noise), sigma/mu ratio, and anomaly detection beyond mean + 2 sigma.",
            analysis="**Purpose.** Per-RB noise/variability profile: sigma_r and the sigma/mu ratio give the relative quality of each sub-band, independent of level.\n\n**Anomalies / health.** Uniform sigma and ratio = homogeneous noise. RBs beyond the threshold (red crosses) = noisy/interfered sub-bands; a localized high ratio = narrowband interference targeting those RBs.")
if 13 in tabs:
    with tabs[13]:
        show_fig(plot_time_anomalies, mags_f, ts_f)
        _fx(r"\mathrm{IQR} = Q_3 - Q_1",
            r"\text{outlier}: \ |H_i| < Q_1 - 3\,\mathrm{IQR} \ \ \text{or} \ \ |H_i| > Q_3 + 3\,\mathrm{IQR}",
            note="Outlier detection (IQR x3) + per-bin (10 s) mean +/- std band.",
            analysis="**Purpose.** Detection of point events (IQR x3 outliers) and mean +/- sigma trend per bin. Spots glitches and drops over time.\n\n**Anomalies / health.** Few/no outliers and a stable mean band = nominal operation. Bursts of outliers = glitches/saturation; a drop of the band = level loss. WARNING: with many zeros (guard band), Q1 near 0 makes the IQR detector insensitive: cross-check with the heatmap.")
if 14 in tabs:
    with tabs[14]:
        show_fig(plot_phase_analysis, phases_f, mags_f)
        _fx(r"R = \left|\,\frac{1}{N}\sum_{i=1}^{N} e^{\,j\varphi_i}\,\right| \qquad \sigma_{\text{circ}} = \sqrt{-2\ln R}\ \ \text{(rad)}",
            note="Mean resultant length R in [0,1] and circular standard deviation (replaces circular variance).",
            analysis="**Purpose.** Global phase coherence: R close to 1 = concentrated phase (stable/LOS channel); low R = dispersed phase. sigma_circ complements the reading.\n\n**Anomalies / health.** High and stable R = good coherence. A drop of R = loss of coherence (CFO, mobility, noise). WARNING: the spike at 0 deg comes from zero-valued RBs (undefined phase rendered as 0): account for it in the interpretation.")
if gaps:
    st.divider(); st.subheader("⚠️ Gaps Detected"); st.dataframe(pd.DataFrame(gaps), width='stretch')
st.markdown(f"**v8.8** | {len(mags_f):,} records | {'6-col' if len(stats['ant_list'])==1 else '8-col'} | vectorized ✅")
