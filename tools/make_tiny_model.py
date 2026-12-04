#!/usr/bin/env python3
"""Make tests/tiny_core.onnx, a stand-in for the separation model that checks run end to end (desktop/smoke.py and the
separator's tests, through STEMS_MODEL_FILE): the model's inputs and outputs, with each source a sixth of the mix.

    uv run tools/make_tiny_model.py
"""
# /// script
# requires-python = ">=3.10"
# dependencies = ["onnx==1.23.2"]
# ///
from pathlib import Path

import onnx
from onnx import TensorProto, helper

SEGMENT, BINS, FRAMES, SOURCES = 343980, 2048, 336, 6


def main():
    shape = lambda name, values: helper.make_tensor(name, TensorProto.INT64, [len(values)], values)
    nodes = [
        helper.make_node("Unsqueeze", ["mix", "axis"], ["one"]),
        helper.make_node("Expand", ["one", "wave_shape"], ["six"]),
        helper.make_node("Mul", ["six", "part"], ["wave"]),
        # The spectrogram branch gives nothing. It reads `mag`, which would otherwise not be an input of the graph.
        helper.make_node("Unsqueeze", ["mag", "axis"], ["mag_one"]),
        helper.make_node("Expand", ["mag_one", "spec_shape"], ["mag_six"]),
        helper.make_node("Mul", ["mag_six", "zero"], ["spec"]),
    ]
    graph = helper.make_graph(
        nodes, "tiny",
        [helper.make_tensor_value_info("mix", TensorProto.FLOAT, [1, 2, SEGMENT]),
         helper.make_tensor_value_info("mag", TensorProto.FLOAT, [1, 4, BINS, FRAMES])],
        [helper.make_tensor_value_info("spec", TensorProto.FLOAT, [1, SOURCES, 4, BINS, FRAMES]),
         helper.make_tensor_value_info("wave", TensorProto.FLOAT, [1, SOURCES, 2, SEGMENT])],
        [shape("axis", [1]), shape("wave_shape", [1, SOURCES, 2, SEGMENT]),
         shape("spec_shape", [1, SOURCES, 4, BINS, FRAMES]),
         helper.make_tensor("part", TensorProto.FLOAT, [], [1 / SOURCES]),
         helper.make_tensor("zero", TensorProto.FLOAT, [], [0.0])])
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)])
    model.ir_version = 8
    onnx.checker.check_model(model)
    path = Path(__file__).resolve().parent.parent / "tests" / "tiny_core.onnx"
    onnx.save(model, str(path))
    print(f"{path}: {path.stat().st_size} bytes")


if __name__ == "__main__":
    main()
