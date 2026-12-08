"""Finds how loud each supplied stem is in the song's full mix, so that the stems can be set to that balance.

The energy of the mix in each frequency band over time is taken as the sum of the stems' energies there, each times a
factor of its own; the factors that fit best are the stems' levels. Energies, not waveforms, are compared: the mix has
usually been mastered, so its waveform is not the sum of any stems. Needs NumPy.
"""
import numpy as np

from align import ANALYSIS_RATE

_FRAME, _HOP = 1024, 512
_EDGES = np.unique(np.round(np.geomspace(40, 3900, 29) * _FRAME / ANALYSIS_RATE).astype(int))   # FFT bins of the bands
_STEPS = 600
_PLAYS = 0.25       # a stem plays in a third of the song if it has this much of its average energy per third there
_AGREE_DB = 4.0     # the most the thirds may typically differ from the whole song for a level to be trusted
_ABSENT_DB = 24.0   # a stem this far below the typical one is not in the mix; also the most that one is turned down
_SMALL_DB = 1.0     # stems that are all this close to the balance are left as they are
_FAINT = 0.01       # a point of a stem with less than this of its band's median energy is as good as silent
_MISS_DB = 3.0      # typically further than this from the mix, the stems do not make it up: levels would be wrong


def _energies(audio, starts):
    """The energy in each band of the frames of `audio` that start at `starts`; silence outside it."""
    window = np.hanning(_FRAME)
    padded = np.concatenate([audio, np.zeros(_FRAME, audio.dtype)])
    inside = (starts >= 0) & (starts < len(audio))
    out = np.zeros((len(starts), len(_EDGES) - 1))
    for i in range(0, len(starts), 2000):
        at = np.where(inside[i:i + 2000], starts[i:i + 2000], len(audio))
        spectrum = np.fft.rfft(padded[at[:, None] + np.arange(_FRAME)] * window)
        out[i:i + len(at)] = np.add.reduceat(np.abs(spectrum) ** 2, _EDGES, axis=1)[:, :-1]
    return out


def _fit(stems, mix):
    """The factors, none negative, for which `stems` (points x stems) times them is closest to `mix`. The distance
    (a beta divergence of 0.5) counts quiet points too, so that loud low notes alone do not decide."""
    factors = np.full(stems.shape[1], mix.sum() / max(stems.sum(), 1e-20))
    for _ in range(_STEPS):
        model = stems @ factors + 1e-9
        factors *= (stems.T @ (mix * model ** -1.5)) / (stems.T @ model ** -0.5 + 1e-20)
    return factors


def levels(reference, parts, to_source):
    """For each of `parts`, its level in `reference` in dB, or None when it cannot be told; None in place of the list when
    the parts together do not account for the reference, as when an instrument of the song is not among them. All are
    audio as align.decode returns it; `to_source` turns a time in the reference into one in the parts."""
    starts = np.arange(0, len(reference) - _FRAME, _HOP)
    middles = (starts + _FRAME / 2) / ANALYSIS_RATE
    there = np.array([round(to_source(t) * ANALYSIS_RATE - _FRAME / 2) for t in middles], dtype=int)
    mix = _energies(reference, starts)
    stems = np.stack([_energies(part, there) for part in parts], axis=-1)
    # Where the stems have next to nothing, no level of theirs can account for what the mix has there, and trying to
    # would raise them all far above it.
    total = stems.sum(axis=-1)
    heard = (mix > max(np.percentile(mix, 10), 1e-9)) & (total > _FAINT * np.median(total, axis=0))

    def fit(frames):
        return 10 * np.log10(_fit(stems[frames][heard[frames]], mix[frames][heard[frames]]) + 1e-20)

    thirds = [slice(len(starts) * i // 3, len(starts) * (i + 1) // 3) for i in range(3)]
    whole = fit(slice(None))
    by_third = [fit(third) for third in thirds]
    model = stems[heard] @ 10 ** (whole / 10)
    if np.median(np.abs(10 * np.log10((model + 1e-9) / (mix[heard] + 1e-9)))) > _MISS_DB:
        return None
    energy = np.array([stems[third].sum(axis=(0, 1)) for third in thirds])
    found = []
    for i in range(len(parts)):
        off = [abs(by_third[n][i] - whole[i]) for n in range(3) if energy[n, i] > _PLAYS * energy[:, i].mean()]
        agreed = len(off) >= 2 and np.median(off) <= _AGREE_DB
        found.append(float(whole[i]) if agreed and whole[i] > np.median(whole) - _ABSENT_DB else None)
    return found


def changes(found):
    """The dB to change each stem by so that they stand to one another as in the mix, from their `levels`. Stems are only
    turned down, so nothing can clip. One whose level could not be told is changed as the typical one is."""
    known = [level for level in found if level is not None]
    if len(known) < 2:
        return [0.0] * len(found)
    down = [max(level - max(known), -_ABSENT_DB) for level in known]
    if -min(down) < _SMALL_DB:
        return [0.0] * len(found)
    typical = float(np.median(down))
    return [round(typical if level is None else max(level - max(known), -_ABSENT_DB), 1) for level in found]
