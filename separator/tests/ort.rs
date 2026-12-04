//! The program from end to end, with ffmpeg and ONNX Runtime. Skipped where ffmpeg is not installed.
//!
//! STEMS_REAL_MODEL=<htdemucs_6s_split_1.onnx> also runs the real model, on the CPU.

use std::path::{Path, PathBuf};
use std::process::Command;

const NAMES: [&str; 6] = ["vocals", "drums", "bass", "guitar", "piano", "other"];
const RATE: usize = 44_100;

fn have_ffmpeg() -> bool {
    Command::new("ffmpeg").arg("-version").output().is_ok_and(|o| o.status.success())
}

struct Scratch(PathBuf);

impl Scratch {
    fn new(name: &str) -> Self {
        let path = std::env::temp_dir().join(format!("separator-{name}-{}", std::process::id()));
        std::fs::create_dir_all(&path).unwrap();
        Self(path)
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// A second of silence, then plucked notes: something with a start that can be found again.
fn song(path: &Path, seconds: usize) {
    let source = format!(
        "aevalsrc=exprs='if(gte(t,1), 0.5*sin(2*PI*(110+55*floor(mod(t*2,4)))*t)*exp(-6*mod(t,0.5)), 0)':s={RATE}:d={seconds}"
    );
    let made = Command::new("ffmpeg").args(["-v", "error", "-f", "lavfi", "-i", &source, "-ac", "2", "-b:a", "192k", "-y"])
        .arg(path).status().unwrap();
    assert!(made.success());
}

fn decode(path: &Path) -> Vec<f32> {
    let out = Command::new("ffmpeg").args(["-v", "error", "-i"]).arg(path)
        .args(["-ac", "2", "-ar", "44100", "-f", "f32le", "-"]).output().unwrap();
    assert!(out.status.success(), "{}", path.display());
    out.stdout.chunks_exact(4).map(|b| f32::from_le_bytes(b.try_into().unwrap())).collect()
}

fn separate(model: &Path, input: &Path, out: &Path, format: &str) -> (Option<i32>, String) {
    let run = Command::new(env!("CARGO_BIN_EXE_stems"))
        .args(["separate", "--device", "cpu", "--format", format, "--input"]).arg(input)
        .arg("--out").arg(out).arg("--models").arg(out.join("models"))
        .env("STEMS_MODEL_FILE", model).output().unwrap();
    (run.status.code(), String::from_utf8_lossy(&run.stdout).into_owned())
}

fn tiny() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../tests/tiny_core.onnx")
}

/// The sum of the six stems, and how many samples it lags behind the mix.
fn summed(mix: &Path, out: &Path, format: &str) -> (Vec<f32>, Vec<f32>, isize) {
    let mix = decode(mix);
    let mut sum = vec![0.0f32; mix.len()];
    for name in NAMES {
        let stem = decode(&out.join(format!("{name}.{format}")));
        assert_eq!(stem.len(), mix.len(), "{name} is not as long as the mix");
        for (s, x) in sum.iter_mut().zip(stem) {
            *s += x;
        }
    }
    let left = |x: &[f32], i: isize| x[(i * 2) as usize] as f64;
    let lag = (-3000isize..=3000)
        .max_by_key(|lag| {
            let dot: f64 = (RATE as isize..2 * RATE as isize).map(|i| left(&mix, i) * left(&sum, i + lag)).sum();
            (dot * 1e6) as i64
        })
        .unwrap();
    (mix, sum, lag)
}

#[test]
fn stems_start_where_the_mix_does() {
    if !have_ffmpeg() {
        eprintln!("skipped: no ffmpeg");
        return;
    }
    let dir = Scratch::new("tiny");
    let input = dir.0.join("song.mp3");
    song(&input, 12);
    for format in ["mp3", "flac"] {
        let out = dir.0.join(format);
        let (code, said) = separate(&tiny(), &input, &out, format);
        assert_eq!(code, Some(0), "{said}");
        assert!(said.contains("Separating 100%"), "{said}");
        let (mix, sum, lag) = summed(&input, &out, format);
        assert_eq!(lag, 0, "{format}");
        let error: f32 = mix.iter().zip(&sum).map(|(a, b)| (a - b).abs()).sum::<f32>() / mix.len() as f32;
        assert!(error < 0.003, "{format}: mean difference {error}");
        assert!(!out.join(".stems-tmp").exists());
    }
}

#[test]
fn a_bad_input_or_model_says_why_and_leaves_nothing() {
    if !have_ffmpeg() {
        eprintln!("skipped: no ffmpeg");
        return;
    }
    let dir = Scratch::new("bad");
    let input = dir.0.join("not-audio.mp3");
    std::fs::write(&input, "this is not audio").unwrap();
    let (code, said) = separate(&tiny(), &input, &dir.0.join("out"), "mp3");
    assert_eq!(code, Some(1), "{said}");
    assert!(said.lines().last().unwrap().contains("ffmpeg"), "{said}");
    song(&input, 2);
    let (code, said) = separate(&dir.0.join("missing.onnx"), &input, &dir.0.join("out"), "mp3");
    assert_eq!(code, Some(3), "{said}");
    assert!(said.lines().last().unwrap().contains("model"), "{said}");
    assert_eq!(std::fs::read_dir(dir.0.join("out")).unwrap().count(), 0);
}

#[test]
fn the_real_model() {
    let Some(model) = std::env::var_os("STEMS_REAL_MODEL") else {
        eprintln!("skipped: set STEMS_REAL_MODEL to run it");
        return;
    };
    let dir = Scratch::new("real");
    let input = dir.0.join("song.mp3");
    song(&input, 20);
    let (code, said) = separate(Path::new(&model), &input, &dir.0.join("out"), "flac");
    assert_eq!(code, Some(0), "{said}");
    let (mix, sum, lag) = summed(&input, &dir.0.join("out"), "flac");
    assert_eq!(lag, 0, "the sync points depend on this");
    let power = |x: &mut dyn Iterator<Item = f32>| x.map(|v| (v as f64).powi(2)).sum::<f64>();
    let signal = power(&mut mix.iter().copied());
    let error = power(&mut mix.iter().zip(&sum).map(|(a, b)| a - b));
    let sdr = 10.0 * (signal / error).log10();
    assert!(sdr > 10.0, "the stems add up to the mix to only {sdr:.1} dB");
}
