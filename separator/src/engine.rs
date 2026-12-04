//! Running the network: ONNX Runtime on the CPU, CoreML or WebGPU.

use std::path::Path;

use ort::session::Session;
use ort::session::builder::GraphOptimizationLevel;
use ort::value::TensorRef;

use crate::spec::SPEC_LEN;
use crate::{BINS, FRAMES, SEGMENT, SOURCES};

/// One segment's result: `spec` is `[SOURCES][4][BINS][FRAMES]`, `wave` is `[SOURCES][2][SEGMENT]`.
pub struct Output {
    pub spec: Vec<f32>,
    pub wave: Vec<f32>,
}

pub trait Engine {
    /// `mix` is `[2][SEGMENT]`, `mag` its spectrogram `[4][BINS][FRAMES]`.
    fn run(&mut self, mix: &[f32], mag: &[f32]) -> Result<Output, String>;
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Device {
    Cpu,
    CoreMl,
    WebGpu,
}

impl Device {
    /// The GPU this build can use, if any.
    pub fn gpu() -> Option<Device> {
        if cfg!(all(target_os = "macos", target_arch = "aarch64")) {
            Some(Device::CoreMl)
        } else if cfg!(all(target_os = "windows", target_arch = "x86_64")) {
            Some(Device::WebGpu)
        } else {
            None
        }
    }

    /// Best first.
    pub fn available() -> Vec<Device> {
        Device::gpu().into_iter().chain([Device::Cpu]).collect()
    }

    pub fn name(self) -> &'static str {
        match self {
            Device::Cpu => "cpu",
            Device::CoreMl => "coreml",
            Device::WebGpu => "webgpu",
        }
    }
}

pub struct Ort {
    session: Session,
    /// Dropped after the session, which uses it.
    _environment: ort::environment::Environment,
}

fn text<E: std::fmt::Display>(error: E) -> String {
    error.to_string()
}

impl Ort {
    /// `threads` 0 leaves the choice to ONNX Runtime. `cache` holds what CoreML compiles, so that only the first start
    /// of a model waits for it.
    pub fn new(model: &Path, device: Device, threads: usize, cache: &Path) -> Result<Self, String> {
        let environment = ort::init().with_telemetry(false).build().map_err(text)?;
        let mut builder = Session::builder(&environment).map_err(text)?;
        // Measured with this model on an M4: full graph optimization saves a tenth of the CPU time and takes 1 GB more,
        // and so do ONNX Runtime's memory arena and memory pattern.
        let level = if device == Device::Cpu { GraphOptimizationLevel::Disable } else { GraphOptimizationLevel::Level1 };
        builder = builder.with_optimization_level(level).map_err(text)?;
        builder = builder.with_memory_pattern(false).map_err(text)?;
        // For the Android emulator on Apple Silicon, which says it has Arm's SME and cannot run it.
        if std::env::var_os("STEMS_NO_SME").is_some() {
            builder = builder.with_config_entry("mlas.disable_kleidiai", "1").map_err(text)?;
        }
        if threads > 0 {
            builder = builder.with_intra_threads(threads).map_err(text)?;
        }
        match device {
            Device::Cpu => {
                let provider = ort::ep::CPU::default().with_arena_allocator(false).build();
                builder = builder.with_execution_providers([provider]).map_err(text)?;
            }
            #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
            Device::CoreMl => {
                std::fs::create_dir_all(cache).map_err(text)?;
                let provider = ort::ep::CoreML::default()
                    .with_model_format(ort::ep::coreml::ModelFormat::MLProgram)
                    .with_compute_units(ort::ep::coreml::ComputeUnits::All)
                    .with_static_input_shapes(true)
                    .with_model_cache_dir(cache.display())
                    .build()
                    .error_on_failure();
                builder = builder.with_execution_providers([provider]).map_err(text)?;
            }
            #[cfg(all(target_os = "windows", target_arch = "x86_64"))]
            Device::WebGpu => {
                let provider = ort::ep::WebGPU::default().build().error_on_failure();
                builder = builder.with_execution_providers([provider]).map_err(text)?;
            }
            #[allow(unreachable_patterns)]
            other => return Err(format!("this build cannot use {}", other.name())),
        }
        let _ = cache;
        let session = builder.commit_from_file(model).map_err(text)?;
        Ok(Self { session, _environment: environment })
    }
}

impl Engine for Ort {
    fn run(&mut self, mix: &[f32], mag: &[f32]) -> Result<Output, String> {
        let inputs = ort::inputs![
            "mix" => TensorRef::from_array_view(([1usize, 2, SEGMENT], mix)).map_err(text)?,
            "mag" => TensorRef::from_array_view(([1usize, 4, BINS, FRAMES], mag)).map_err(text)?,
        ];
        let outputs = self.session.run(inputs).map_err(text)?;
        let take = |name: &str, len: usize| -> Result<Vec<f32>, String> {
            let (_, data) = outputs.get(name).ok_or_else(|| format!("the model has no output {name}"))?
                .try_extract_tensor::<f32>().map_err(text)?;
            if data.len() != len {
                return Err(format!("the model's output {name} has {} values instead of {len}", data.len()));
            }
            Ok(data.to_vec())
        };
        Ok(Output { spec: take("spec", SOURCES * SPEC_LEN)?, wave: take("wave", SOURCES * 2 * SEGMENT)? })
    }
}

/// A stand-in for tests: source `i` is the mix times `gains[i]`, returned as audio, or with `spectrogram` set, every
/// other source through the spectrogram.
pub struct Fake {
    pub gains: [f32; SOURCES],
    pub spectrogram: bool,
    pub runs: usize,
}

impl Fake {
    pub fn new(gains: [f32; SOURCES]) -> Self {
        Self { gains, spectrogram: false, runs: 0 }
    }
}

impl Engine for Fake {
    fn run(&mut self, mix: &[f32], mag: &[f32]) -> Result<Output, String> {
        self.runs += 1;
        let mut spec = vec![0.0; SOURCES * SPEC_LEN];
        let mut wave = vec![0.0; SOURCES * 2 * SEGMENT];
        for (i, gain) in self.gains.iter().enumerate() {
            if self.spectrogram && i % 2 == 0 {
                for (out, x) in spec[i * SPEC_LEN..][..SPEC_LEN].iter_mut().zip(mag) {
                    *out = x * gain;
                }
            } else {
                for (out, x) in wave[i * 2 * SEGMENT..][..2 * SEGMENT].iter_mut().zip(mix) {
                    *out = x * gain;
                }
            }
        }
        Ok(Output { spec, wave })
    }
}
