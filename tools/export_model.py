#!/usr/bin/env python3
"""Make the separation model: export only the network of Demucs' htdemucs_6s, from the official checkpoint, to ONNX.

    uv run tools/export_model.py --out <folder>

The model takes `mix` [1,2,343980] and its spectrogram `mag` [1,4,2048,336] and gives `spec` [1,6,4,2048,336] and
`wave` [1,6,2,343980]; a source is istft(spec) + wave. Its large weights are stored as float16, which halves the download,
and are cast back to float32 as it runs. The spectrogram and its inverse are done by separator/src/spec.rs,
whose golden values this writes too. After a new export, put the printed size and SHA-256 in separator/src/model.rs,
under a new file name and release.

The pins matter: this reaches into HTDemucs 4.0.1.
"""
# /// script
# requires-python = "==3.12.*"
# dependencies = ["torch==2.6.0", "torchaudio==2.6.0", "demucs==4.0.1", "numpy==2.2.6", "onnx==1.23.2", "onnxsim==0.8.1",
#                 "onnxruntime==1.32.0"]
# ///
import argparse
import functools
import hashlib
from pathlib import Path

import numpy as np
import onnx
import onnxruntime
import torch
from demucs.pretrained import get_model
from onnx import TensorProto, helper, numpy_helper
from onnxsim import simplify

SEGMENT, BINS, FRAMES, SOURCES = 343980, 2048, 336, 6
GOLDEN_STEP = 1009   # as in separator/src/spec.rs
ROOT = Path(__file__).resolve().parent.parent


class Core(torch.nn.Module):
    """HTDemucs with the spectrogram handed in and the complex output handed back."""

    def __init__(self, model):
        super().__init__()
        self.model = model

    def forward(self, mix, mag):
        model, held = self.model, {}
        model._spec = lambda x: mag
        model._magnitude = lambda z: z
        model._mask = lambda z, x: x   # (B, S, 4, Fr, T), already de-normalized

        def keep(z, length=None, scale=0):
            held["z"] = z
            return 0

        model._ispec = keep
        wave = model(mix)              # the time branch alone
        return held["z"], wave


def halve_weights(model):
    """Store every large float32 tensor as float16, with a Cast back to float32 in its place."""
    graph, casts, weights, nodes = model.graph, [], [], []

    def halved(name, tensor):
        if tensor.data_type != TensorProto.FLOAT or np.prod(tensor.dims) < 1024:
            return False
        values = numpy_helper.to_array(tensor)
        if np.abs(values).max() >= 65000:   # float16 ends there
            return False
        weights.append(numpy_helper.from_array(values.astype(np.float16), f"{name}_fp16"))
        casts.append(helper.make_node("Cast", [f"{name}_fp16"], [name], name=f"{name}_cast", to=TensorProto.FLOAT))
        return True

    kept = [t for t in graph.initializer if not halved(t.name, t)]
    for node in graph.node:
        value = next((a.t for a in node.attribute if a.name == "value"), None) if node.op_type == "Constant" else None
        if value is None or not halved(node.output[0], value):
            nodes.append(node)
    del graph.initializer[:], graph.node[:]
    graph.initializer.extend(kept + weights)
    graph.node.extend(casts + nodes)
    onnx.checker.check_model(model)
    return model


def noise(seed, n):
    """The generator in separator/src/spec.rs's test."""
    out, x = np.empty(n, np.float32), seed
    for i in range(n):
        x = (x * 1664525 + 1013904223) & 0xFFFFFFFF
        out[i] = (x >> 8) / (1 << 24) - 0.5
    return out


def as_complex(z):
    b, s, c, fr, t = z.shape
    return torch.view_as_complex(z.view(b, s, -1, 2, fr, t).permute(0, 1, 2, 4, 5, 3).contiguous())


def sdr(want, got):
    return float(10 * torch.log10((want ** 2).sum() / (((want - got) ** 2).sum() + 1e-20)))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", required=True, type=Path, help="where to write the model")
    ap.add_argument("--golden", type=Path, default=ROOT / "separator/tests/golden/spec.bin")
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    torch.load = functools.partial(torch.load, weights_only=False)   # the official Demucs checkpoint
    torch.backends.mha.set_fastpath_enabled(False)
    model = get_model("htdemucs_6s").models[0].eval()
    spec, magnitude, ispec = model._spec, model._magnitude, model._ispec

    with torch.no_grad():
        mix = torch.from_numpy(noise(1, 2 * SEGMENT).reshape(1, 2, SEGMENT))
        mag = magnitude(spec(mix))
        other = torch.from_numpy(noise(2, 4 * BINS * FRAMES).reshape(1, 1, 4, BINS, FRAMES))
        wave = ispec(as_complex(other), SEGMENT)
        golden = np.concatenate([mag.numpy().ravel()[::GOLDEN_STEP], wave.numpy().ravel()[::GOLDEN_STEP]])
        args.golden.write_bytes(golden.astype("<f4").tobytes())

        reference = model(mix * 0.3)
        core = Core(model)
        mag = magnitude(spec(mix * 0.3))
        raw = args.out / "raw.onnx"
        torch.onnx.export(core, (mix * 0.3, mag), str(raw), input_names=["mix", "mag"], output_names=["spec", "wave"],
                          opset_version=17, dynamo=False)

    simplified, ok = simplify(onnx.load(str(raw)))
    if not ok:
        raise SystemExit("onnxsim could not verify the simplified model")
    path = args.out / "htdemucs_6s_split_1.onnx"
    onnx.save(halve_weights(simplified), str(path))
    raw.unlink()

    session = onnxruntime.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    z, w = session.run(["spec", "wave"], {"mix": (mix * 0.3).numpy(), "mag": mag.numpy()})
    with torch.no_grad():
        result = ispec(as_complex(torch.from_numpy(z)), SEGMENT) + torch.from_numpy(w)
    found = [round(sdr(reference[0, i], result[0, i]), 1) for i in range(SOURCES)]
    print("SDR against PyTorch, per source (dB):", found)
    if min(found) < 40:
        raise SystemExit("the exported model does not match PyTorch")
    data = path.read_bytes()
    print(f"{path}\nsize: {len(data)}\nsha256: {hashlib.sha256(data).hexdigest()}")


if __name__ == "__main__":
    main()
