//! Cutting a song into the model's segments and joining the results: 25% overlap, linear fades, overlap-add. Audio is
//! read and written a segment at a time as raw 32-bit floats, interleaved stereo, so memory does not grow with the song.

use std::fs::File;
use std::io::{BufWriter, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};

use crate::engine::Engine;
use crate::spec::{SPEC_LEN, Spectrogram};
use crate::{Error, SEGMENT, SOURCES};

pub const OVERLAP: usize = SEGMENT / 4;
pub const STRIDE: usize = SEGMENT - OVERLAP;
/// Bytes in one stereo sample frame.
pub const FRAME: usize = 8;
/// The loudest sample the stems may reach.
const CEILING: f32 = 0.99;

/// How many segments cover `total` sample frames.
pub fn count(total: usize) -> usize {
    if total <= SEGMENT { 1 } else { 1 + (total - SEGMENT).div_ceil(STRIDE) }
}

/// The weight of each sample of a segment: it rises over the overlap and falls over it again, and is never zero, so that
/// the first and last samples of a song survive.
fn window() -> Vec<f32> {
    (0..SEGMENT).map(|i| ((i + 1).min(SEGMENT - i) as f32 / (OVERLAP + 1) as f32).min(1.0)).collect()
}

/// The one gain all stems get, so that none clips and together they still add up to the song.
pub fn shared_gain(peak: f32) -> f32 {
    if peak > CEILING { CEILING / peak } else { 1.0 }
}

pub struct Separated {
    /// One raw file per source, in the model's order.
    pub files: Vec<PathBuf>,
    /// The loudest sample of any of them.
    pub peak: f32,
}

/// Separate the raw audio in `mix` into `dir`. `progress` is called with the percentage done.
pub fn separate(
    engine: &mut dyn Engine,
    mix: &Path,
    dir: &Path,
    cancel: &AtomicBool,
    progress: &mut dyn FnMut(usize),
) -> Result<Separated, Error> {
    let mut input = File::open(mix)?;
    let total = input.metadata()?.len() as usize / FRAME;
    if total == 0 {
        return Err(Error::Other("the file has no audio".into()));
    }
    let files: Vec<PathBuf> = (0..SOURCES).map(|i| dir.join(format!("source{i}.f32"))).collect();
    let mut outputs = files.iter().map(|f| File::create(f).map(BufWriter::new)).collect::<Result<Vec<_>, _>>()?;
    let spectrogram = Spectrogram::new();
    let window = window();
    let mut sum = vec![0.0f32; SOURCES * 2 * SEGMENT];
    let mut weight = vec![0.0f32; SEGMENT];
    let mut segment = vec![0.0f32; 2 * SEGMENT];
    let mut bytes = Vec::new();
    let mut peak = 0.0f32;
    let chunks = count(total);
    for chunk in 0..chunks {
        if cancel.load(Ordering::Relaxed) {
            return Err(Error::Cancelled);
        }
        let start = chunk * STRIDE;
        let len = SEGMENT.min(total - start);
        input.seek(SeekFrom::Start((start * FRAME) as u64))?;
        bytes.resize(len * FRAME, 0);
        input.read_exact(&mut bytes)?;
        segment.fill(0.0);
        for (i, frame) in bytes.chunks_exact(FRAME).enumerate() {
            segment[i] = finite(f32::from_le_bytes(frame[..4].try_into().unwrap()));
            segment[SEGMENT + i] = finite(f32::from_le_bytes(frame[4..].try_into().unwrap()));
        }
        let mag = spectrogram.magnitude(&segment);
        let mut result = engine.run(&segment, &mag).map_err(Error::Engine)?;
        // The result is the inverse of the spectrogram branch plus the waveform branch.
        std::thread::scope(|scope| {
            let spectrogram = &spectrogram;
            for (spec, wave) in result.spec.chunks_exact(SPEC_LEN).zip(result.wave.chunks_exact_mut(2 * SEGMENT)) {
                scope.spawn(move || spectrogram.add_inverse(spec, wave));
            }
        });
        if result.wave.iter().any(|x| !x.is_finite()) {
            return Err(Error::Engine("the model returned values that are not numbers".into()));
        }
        for (sum, wave) in sum.chunks_exact_mut(SEGMENT).zip(result.wave.chunks_exact(SEGMENT)) {
            for i in 0..len {
                sum[i] += wave[i] * window[i];
            }
        }
        for i in 0..len {
            weight[i] += window[i];
        }
        // What no later segment reaches is finished.
        let done = if chunk + 1 == chunks { len } else { STRIDE };
        for (source, output) in outputs.iter_mut().enumerate() {
            let (left, right) = sum[source * 2 * SEGMENT..][..2 * SEGMENT].split_at(SEGMENT);
            bytes.clear();
            for i in 0..done {
                for value in [left[i] / weight[i], right[i] / weight[i]] {
                    peak = peak.max(value.abs());
                    bytes.extend_from_slice(&value.to_le_bytes());
                }
            }
            output.write_all(&bytes)?;
        }
        for channel in sum.chunks_exact_mut(SEGMENT) {
            channel.copy_within(done.., 0);
            channel[SEGMENT - done..].fill(0.0);
        }
        weight.copy_within(done.., 0);
        weight[SEGMENT - done..].fill(0.0);
        progress((chunk + 1) * 100 / chunks);
    }
    for mut output in outputs {
        output.flush()?;
    }
    Ok(Separated { files, peak })
}

fn finite(x: f32) -> f32 {
    if x.is_finite() { x } else { 0.0 }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::engine::Fake;
    use crate::testing::{Scratch, read_f32, tone, write_f32};

    const GAINS: [f32; SOURCES] = [0.3, 0.25, 0.2, 0.12, 0.08, 0.05];

    fn run(total: usize, gains: [f32; SOURCES], level: f32) -> (Vec<f32>, Vec<Vec<f32>>, f32, usize) {
        let dir = Scratch::new();
        let mix = tone(total, level);
        write_f32(&dir.0.join("mix.f32"), &mix);
        let mut engine = Fake::new(gains);
        let mut last = 0;
        let done = separate(&mut engine, &dir.0.join("mix.f32"), &dir.0, &AtomicBool::new(false), &mut |p| {
            assert!(p >= last);
            last = p;
        })
        .unwrap();
        assert_eq!(last, 100);
        (mix, done.files.iter().map(|f| read_f32(f)).collect(), done.peak, engine.runs)
    }

    fn check(total: usize, chunks: usize) {
        let (mix, stems, _, runs) = run(total, GAINS, 0.5);
        assert_eq!(runs, chunks, "{total} samples");
        for (i, stem) in stems.iter().enumerate() {
            assert_eq!(stem.len(), mix.len(), "{total} samples, source {i}");
        }
        // The stems add up to the song everywhere, the first and last samples and the joins included.
        for (j, x) in mix.iter().enumerate() {
            let added: f32 = stems.iter().map(|s| s[j]).sum();
            assert!((added - x).abs() < 2e-3, "{total} samples, value {j}: {added} against {x}");
        }
        for (j, x) in mix.iter().enumerate().step_by(97) {
            assert!((stems[1][j] - x * GAINS[1]).abs() < 1e-5, "source 1, value {j}");
        }
    }

    #[test]
    fn counts_segments() {
        assert_eq!(count(1), 1);
        assert_eq!(count(SEGMENT), 1);
        assert_eq!(count(SEGMENT + 1), 2);
        assert_eq!(count(SEGMENT + STRIDE), 2);
        assert_eq!(count(SEGMENT + STRIDE + 1), 3);
    }

    #[test]
    fn short_input() {
        check(1000, 1);
    }

    #[test]
    fn exact_multiples() {
        check(SEGMENT, 1);
        check(SEGMENT + STRIDE, 2);
    }

    #[test]
    fn longer_input() {
        check(SEGMENT + 2 * STRIDE + 12345, 4);
    }

    #[test]
    fn through_the_spectrogram() {
        let dir = Scratch::new();
        let mix = tone(SEGMENT + STRIDE, 0.5);
        write_f32(&dir.0.join("mix.f32"), &mix);
        let mut engine = Fake::new(GAINS);
        engine.spectrogram = true;
        let done = separate(&mut engine, &dir.0.join("mix.f32"), &dir.0, &AtomicBool::new(false), &mut |_| {}).unwrap();
        let stems: Vec<Vec<f32>> = done.files.iter().map(|f| read_f32(f)).collect();
        // Everywhere but the two ends of the song, the joins between segments included.
        for (j, x) in mix.iter().enumerate().skip(8192).take(mix.len() - 16384) {
            let added: f32 = stems.iter().map(|s| s[j]).sum();
            assert!((added - x).abs() < 5e-3, "value {j}: {added} against {x}");
        }
    }

    #[test]
    fn shared_gain_only_when_needed() {
        assert_eq!(shared_gain(0.5), 1.0);
        assert!((shared_gain(1.98) - 0.5).abs() < 1e-6);
        let (_, stems, peak, _) = run(5000, [2.0, 0.5, 0.0, 0.0, 0.0, 0.0], 0.8);
        let loudest = stems.iter().flatten().fold(0.0f32, |a, b| a.max(b.abs()));
        assert_eq!(peak, loudest);
        assert!(peak > 1.0 && peak * shared_gain(peak) <= CEILING + 1e-6);
    }

    #[test]
    fn cancel_stops_before_the_next_segment() {
        let dir = Scratch::new();
        write_f32(&dir.0.join("mix.f32"), &tone(SEGMENT * 3, 0.5));
        let cancel = AtomicBool::new(false);
        let mut engine = Fake::new(GAINS);
        let result = separate(&mut engine, &dir.0.join("mix.f32"), &dir.0, &cancel, &mut |_| cancel.store(true, Ordering::Relaxed));
        assert!(matches!(result, Err(Error::Cancelled)));
        assert_eq!(engine.runs, 1);
    }
}
