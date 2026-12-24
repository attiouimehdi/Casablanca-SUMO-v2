"""Speed limits and simulated speeds of Casablanca-SUMO v2.2, compared with published Waze travel times.

Usage: python check_speeds.py <release_dir> <work_dir> [waze.xlsx]
  <release_dir> = unzipped Casablanca-SUMO-v2.2 (or a clone of the GitHub tag v2.2)
  <work_dir>    = folder for the SUMO outputs (existing outputs are reused)
  waze.xlsx     = spreadsheet of doi:10.17632/8hj76bpzpv.1 (not redistributed here)
Needs SUMO (pip install eclipse-sumo), numpy, pandas, scipy, openpyxl. The release is only read.
"""
import gzip, os, re, subprocess, sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
import numpy as np, pandas as pd, sumo
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import connected_components, dijkstra
from scipy.spatial import cKDTree

REL, WORK = map(os.path.abspath, sys.argv[1:3]); os.makedirs(WORK, exist_ok=True)
NET = os.path.join(REL, 'network', 'casablanca_real.net.xml.gz'); SUMO = os.path.join(sumo.SUMO_HOME, 'bin', 'sumo')
ARCH = ['night', 'normal', 'friday_prayer', 'rush_hour', 'ramadan_iftar']


def simulate(s):
    """Released archetype, unchanged; edge means exclude the first 15 minutes (empty network)."""
    out = os.path.join(WORK, f'{s}.edges.xml')
    if not os.path.exists(out):
        add = os.path.join(WORK, f'{s}.add.xml'); tmp = f'{s}.tmp.xml'
        with open(add, 'w') as f:
            f.write(f'<additional><edgeData id="e" file="{tmp}" begin="900" end="3600" excludeEmpty="true"/></additional>')
        subprocess.run([SUMO, '-n', NET, '-r', os.path.join(REL, 'routes', f'{s}.rou.xml'), '-a', add, '-b', '0', '-e', '3600',
                        '--step-length', '1', '--time-to-teleport', '300', '--no-step-log', '--no-warnings',
                        '--summary-output', os.path.join(WORK, f'{s}.summary.xml')], check=True)
        os.replace(os.path.join(WORK, tmp), out)
    return pd.DataFrame([e.attrib for e in ET.parse(out).iter('edge')]).set_index('id')


def mean_speed(path):
    a = [x.attrib for x in ET.parse(path).iter('step')]
    r = np.array([float(x['running']) for x in a]); v = np.array([float(x['meanSpeed']) for x in a])
    return 3.6 * (r * v)[v >= 0].sum() / r[v >= 0].sum()


print('SUMO', subprocess.run([SUMO, '--version'], capture_output=True, text=True).stdout.split('\n')[0])
E, J = [], {}
for _, el in ET.iterparse(gzip.open(NET)):
    if el.tag == 'location':
        ox, oy = map(float, el.get('netOffset').split(',')); x0, y0, x1, y1 = map(float, el.get('convBoundary').split(','))
    elif el.tag == 'junction' and el.get('type') != 'internal':
        J[el.get('id')] = float(el.get('x')), float(el.get('y'))
    elif el.tag == 'edge':
        if el.get('function') != 'internal':
            l = el.findall('lane')
            E.append((el.get('id'), el.get('from'), el.get('to'), (el.get('type') or '').split('|')[0].replace('highway.', ''),
                      float(l[0].get('length')), max(float(q.get('speed')) for q in l), len(l)))
        el.clear()
E = pd.DataFrame(E, columns=['id', 'u', 'v', 'type', 'm', 'ms', 'lanes']).set_index('id'); kmh = (E.ms * 3.6).round()
print('== Lane-km at the netconvert default limit')
for t, d in (('trunk', 100), ('primary', 100), ('secondary', 100), ('tertiary', 80), ('residential', 50)):
    k = E.type == t; w = E.m * E.lanes
    print(f'  {t:12} {d:3} km/h: {100 * w[k & (kmh == d)].sum() / w[k].sum():.0f} %')

with ThreadPoolExecutor(3) as p: sim = dict(zip(ARCH, p.map(simulate, ARCH)))
print('== Vehicle-km by speed limit | network mean speed km/h, released and rerun')
for s in ARCH:
    d = sim[s]; vkm = (d.sampledSeconds.astype(float) * d.speed.astype(float)).reindex(E.index).fillna(0)
    a, b = (mean_speed(q) for q in (os.path.join(REL, 'output', f'{s}_summary.xml'), os.path.join(WORK, f'{s}.summary.xml')))
    print(f'  {s:14} >50: {100 * vkm[kmh > 50].sum() / vkm.sum():.0f} %  >=80: {100 * vkm[kmh >= 80].sum() / vkm.sum():.0f} %  | {a:.1f} {b:.1f}')
if len(sys.argv) < 4: sys.exit()


def utm29(lat, lon):
    """WGS84 to UTM 29N in metres (Snyder series)."""
    a, e2 = 6378137., .00669437999014; ep = e2 / (1 - e2); p = np.radians(lat); l = np.radians(np.asarray(lon) + 9)
    N = a / np.sqrt(1 - e2 * np.sin(p) ** 2); T = np.tan(p) ** 2; C = ep * np.cos(p) ** 2; A = l * np.cos(p)
    M = a * ((1 - e2 / 4 - 3 * e2 ** 2 / 64) * p - (3 * e2 / 8 + 3 * e2 ** 2 / 32) * np.sin(2 * p) + 15 * e2 ** 2 / 256 * np.sin(4 * p))
    return (.9996 * N * (A + (1 - T + C) * A ** 3 / 6) + 5e5,
            .9996 * (M + N * np.tan(p) * (A ** 2 / 2 + (5 - T + 9 * C + 4 * C ** 2) * A ** 4 / 24)))


# Waze: one sheet per day (Monday first), 20 trips in each of 22 districts, 24 hourly durations.
W = []; X = pd.read_excel(sys.argv[3], sheet_name=None, header=None)
for day, k in enumerate(k for k in X if 'day' in k):
    m = X[k].iloc[:, :60].apply(pd.to_numeric, errors='coerce'); m = m[m[5].notna() & m[9].notna()].reset_index(drop=True)
    km = m[11].where(m[11] <= 20, m[11] / 1000)                    # some cells lost their decimal point
    for h in range(24):
        t = m[12 + h].where(m[12 + h] < 1000, m[12 + h] / 1000); i = m[36 + h]
        true_km = t / (i / 10 ** np.round(np.log10(i / (t / km))))  # the authors' index is minutes per km of that hour
        W.append(pd.DataFrame(dict(day=day, trip=m.index, hour=h, la=m[5], lo=m[6], lb=m[9], lp=m[10], km=true_km, mn=t)))
W = pd.concat(W); assert W.notna().all().all()
names = pd.unique(pd.concat([E.u, E.v])); N = {x: i for i, x in enumerate(names)}; n = len(N)
u, v = E.u.map(N).values, E.v.map(N).values; L = E.m.values; free = L / E.ms.values; P = np.array([J[x] for x in names])
comp = connected_components(csr_matrix((np.ones(len(u)), (u, v)), (n, n)), connection='strong')[1]
main = np.where(comp == np.bincount(comp).argmax())[0]; tree = cKDTree(P[main])
T0 = W[(W.day == 0) & (W.hour == 0)]; ok = np.ones(len(T0), bool); ends = []
for a, b in (('la', 'lo'), ('lb', 'lp')):
    x, y = utm29(T0[a].values, T0[b].values); q = np.c_[x + ox, y + oy]; d, i = tree.query(q); ends.append(main[i])
    ok &= (d < 150) & (q > [x0, y0]).all(1) & (q < [x1, y1]).all(1)  # both ends in the network, within 150 m of a junction
ok &= ends[0] != ends[1]; trips = T0.trip.values[ok]; o, a = ends[0][ok], ends[1][ok]


def fastest(c):
    """Total km and minutes of the fastest paths under edge times c (s)."""
    k = np.lexsort((c, v, u)); k = k[np.r_[True, (np.diff(u[k]) != 0) | (np.diff(v[k]) != 0)]]  # best of parallel edges
    D, pred = dijkstra(csr_matrix((c[k] + 1e-9, (u[k], v[k])), (n, n)), indices=o, return_predecessors=True)
    long = dict(zip(zip(u[k], v[k]), L[k])); km = 0
    for r in range(len(o)):
        w = a[r]
        while w != o[r]: km += long[pred[r, w], w] / 1000; w = pred[r, w]
    return km, D[range(len(o)), a].sum() / 60


W = W[W.trip.isin(trips) & (W.day < 5)]
print(f'== Mean speed (total km / total time), {len(trips)} origin-destination pairs, Monday to Friday | Waze, simulated')
for s, h in (('night', [23, 0, 1, 2, 3, 4, 5]), ('normal', range(10, 17)), ('rush_hour', [7, 8, 9, 17, 18, 19])):
    w = W[W.hour.isin(h)]; t = sim[s].traveltime.astype(float).reindex(E.index).values
    km, mn = fastest(np.fmax(t, free))                              # edges without traffic run at free flow
    print(f'  {s:10} {60 * w.km.sum() / w.mn.sum():.1f} {60 * km / mn:.1f}')
