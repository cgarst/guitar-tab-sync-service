//! The spectrogram and its inverse as Demucs 4.0.1 computes them (HTDemucs `_spec`, `_magnitude` and `_ispec`). The
//! exported model holds only the network, so these run here.

use std::sync::Arc;

use realfft::num_complex::Complex;
use realfft::{ComplexToReal, RealFftPlanner, RealToComplex};

use crate::{BINS, FRAMES, SEGMENT};

const N_FFT: usize = 4096;
const HOP: usize = 1024;
/// Demucs' own reflect padding, around torch.stft's centering.
const PAD: usize = HOP / 2 * 3;
const PADDED: usize = SEGMENT + PAD + (PAD + FRAMES * HOP - SEGMENT);
const CENTER: usize = N_FFT / 2;
const SIGNAL: usize = PADDED + 2 * CENTER;
/// torch.stft's frames; the first two and the last two are dropped.
const ALL_FRAMES: usize = 1 + PADDED / HOP;
const SKIP: usize = 2;

/// Values in one source's spectrogram: two audio channels, each real and imaginary, by bin and frame.
pub const SPEC_LEN: usize = 4 * BINS * FRAMES;

pub struct Spectrogram {
    forward: Arc<dyn RealToComplex<f32>>,
    inverse: Arc<dyn ComplexToReal<f32>>,
    window: Vec<f32>,
    /// The sum of the squared windows over every frame, which the inverse divides by.
    envelope: Vec<f32>,
}

fn reflect(x: &[f32], left: usize, right: usize) -> Vec<f32> {
    let n = x.len();
    let mut out = Vec::with_capacity(left + n + right);
    out.extend((1..=left).rev().map(|i| x[i]));
    out.extend_from_slice(x);
    out.extend((1..=right).map(|i| x[n - 1 - i]));
    out
}

impl Default for Spectrogram {
    fn default() -> Self {
        Self::new()
    }
}

impl Spectrogram {
    pub fn new() -> Self {
        let mut planner = RealFftPlanner::<f32>::new();
        // A periodic Hann window.
        let window: Vec<f32> =
            (0..N_FFT).map(|i| (0.5 - 0.5 * (2.0 * std::f64::consts::PI * i as f64 / N_FFT as f64).cos()) as f32).collect();
        let mut envelope = vec![0.0f32; SIGNAL];
        for t in 0..ALL_FRAMES {
            for (i, w) in window.iter().enumerate() {
                envelope[t * HOP + i] += w * w;
            }
        }
        Self { forward: planner.plan_fft_forward(N_FFT), inverse: planner.plan_fft_inverse(N_FFT), window, envelope }
    }

    /// `mix` is one segment, left channel then right. The result is `[4][BINS][FRAMES]`: left real, left imaginary,
    /// right real, right imaginary.
    pub fn magnitude(&self, mix: &[f32]) -> Vec<f32> {
        assert_eq!(mix.len(), 2 * SEGMENT);
        let mut out = vec![0.0f32; SPEC_LEN];
        let scale = 1.0 / (N_FFT as f32).sqrt();
        let mut frame = self.forward.make_input_vec();
        let mut bins = self.forward.make_output_vec();
        let mut scratch = self.forward.make_scratch_vec();
        for (channel, audio) in mix.chunks_exact(SEGMENT).enumerate() {
            let padded = reflect(&reflect(audio, PAD, PADDED - SEGMENT - PAD), CENTER, CENTER);
            for t in 0..FRAMES {
                let start = (t + SKIP) * HOP;
                for i in 0..N_FFT {
                    frame[i] = padded[start + i] * self.window[i];
                }
                self.forward.process_with_scratch(&mut frame, &mut bins, &mut scratch).expect("buffer sizes are fixed");
                for f in 0..BINS {
                    out[(2 * channel * BINS + f) * FRAMES + t] = bins[f].re * scale;
                    out[((2 * channel + 1) * BINS + f) * FRAMES + t] = bins[f].im * scale;
                }
            }
        }
        out
    }

    /// Adds the inverse of one source's spectrogram (laid out as `magnitude` returns it) to `out`, left then right.
    pub fn add_inverse(&self, spec: &[f32], out: &mut [f32]) {
        assert_eq!(spec.len(), SPEC_LEN);
        assert_eq!(out.len(), 2 * SEGMENT);
        // The inverse FFT is unnormalized, and the forward transform divided by sqrt(N_FFT).
        let scale = 1.0 / (N_FFT as f32).sqrt();
        let mut bins = self.inverse.make_input_vec();
        let mut frame = self.inverse.make_output_vec();
        let mut scratch = self.inverse.make_scratch_vec();
        for (channel, audio) in out.chunks_exact_mut(SEGMENT).enumerate() {
            let mut signal = vec![0.0f32; SIGNAL];
            for t in 0..FRAMES {
                for f in 0..BINS {
                    bins[f] = Complex::new(
                        spec[(2 * channel * BINS + f) * FRAMES + t],
                        spec[((2 * channel + 1) * BINS + f) * FRAMES + t],
                    );
                }
                bins[0].im = 0.0; // a real signal has none, and torch ignores what is there
                bins[BINS] = Complex::new(0.0, 0.0); // the top bin the model leaves out
                self.inverse.process_with_scratch(&mut bins, &mut frame, &mut scratch).expect("buffer sizes are fixed");
                let start = (t + SKIP) * HOP;
                for i in 0..N_FFT {
                    signal[start + i] += frame[i] * scale * self.window[i];
                }
            }
            let offset = CENTER + PAD;
            for (i, sample) in audio.iter_mut().enumerate() {
                *sample += signal[offset + i] / self.envelope[offset + i];
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The same generator as tools/export_model.py, so both sides start from identical input.
    fn noise(seed: u32, n: usize) -> Vec<f32> {
        let mut x = seed;
        (0..n)
            .map(|_| {
                x = x.wrapping_mul(1_664_525).wrapping_add(1_013_904_223);
                ((x >> 8) as f32 / (1u32 << 24) as f32) - 0.5
            })
            .collect()
    }

    fn sdr(want: &[f32], got: impl Iterator<Item = f32>) -> f64 {
        let (mut signal, mut error) = (0.0f64, 0.0f64);
        for (w, g) in want.iter().zip(got) {
            signal += (*w as f64).powi(2);
            error += (*w as f64 - g as f64).powi(2);
        }
        10.0 * (signal / (error + 1e-30)).log10()
    }

    /// tests/golden/spec.bin: every GOLDEN_STEP-th value of torch's magnitude of noise(1), then of torch's inverse of
    /// noise(2) read as one source's spectrogram.
    #[test]
    fn matches_demucs() {
        const GOLDEN_STEP: usize = 1009;
        let bytes = include_bytes!("../tests/golden/spec.bin");
        let golden: Vec<f32> = bytes.chunks_exact(4).map(|b| f32::from_le_bytes(b.try_into().unwrap())).collect();
        let spectrogram = Spectrogram::new();
        let mag = spectrogram.magnitude(&noise(1, 2 * SEGMENT));
        let mut wave = vec![0.0; 2 * SEGMENT];
        spectrogram.add_inverse(&noise(2, SPEC_LEN), &mut wave);
        let split = mag.len().div_ceil(GOLDEN_STEP);
        assert_eq!(golden.len(), split + wave.len().div_ceil(GOLDEN_STEP));
        let forward = sdr(&golden[..split], mag.iter().step_by(GOLDEN_STEP).copied());
        let back = sdr(&golden[split..], wave.iter().step_by(GOLDEN_STEP).copied());
        println!("forward {forward:.1} dB, inverse {back:.1} dB");
        assert!(forward > 100.0 && back > 100.0, "forward {forward:.1} dB, inverse {back:.1} dB");
    }

    #[test]
    fn inverse_of_magnitude_returns_the_audio() {
        // A smooth signal: it has nothing in the top bin, which the model's spectrogram leaves out.
        let audio: Vec<f32> = (0..2 * SEGMENT).map(|i| ((i % SEGMENT) as f32 * 0.031).sin() * 0.4).collect();
        let spectrogram = Spectrogram::new();
        let mut back = vec![0.0; 2 * SEGMENT];
        spectrogram.add_inverse(&spectrogram.magnitude(&audio), &mut back);
        // As in Demucs, the first and last frames are dropped, so the very ends of a segment do not come back whole.
        let inside = N_FFT..SEGMENT - N_FFT;
        let found = sdr(&audio[inside.clone()], back[inside].iter().copied());
        assert!(found > 60.0, "{found:.1} dB");
    }
}
