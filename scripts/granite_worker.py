"""Run IBM Granite inference in the isolated TerraTorch environment."""
from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    input_dir, checkpoint_path, config_path, output_path, metadata_path, dataset_bands_json = sys.argv[1:7]
    try:
        import numpy as np
        import torch
        from terratorch.cli_tools import LightningInferenceModel

        model = LightningInferenceModel.from_config(
            config_path,
            checkpoint_path,
            json.loads(dataset_bands_json),
        )
        # LightningInferenceModel wraps the LightningModule; it is not itself
        # a torch.nn.Module. Put the underlying model in eval mode.
        inference_model = getattr(model, "model", model)
        eval_method = getattr(inference_model, "eval", None)
        if callable(eval_method):
            eval_method()

        # The published training config includes rich progress and training
        # callbacks. They are not useful for batch inference and RichProgressBar
        # fails in this non-interactive worker process. Keep inference single
        # process so small AOIs do not pay for spawning many data workers.
        trainer = getattr(model, "trainer", None)
        if trainer is not None:
            trainer.enable_progress_bar = False
            callbacks = getattr(trainer, "callbacks", None)
            if isinstance(callbacks, list):
                callbacks.clear()
        datamodule = getattr(model, "datamodule", None)
        if datamodule is not None and hasattr(datamodule, "num_workers"):
            datamodule.num_workers = 0

        with torch.inference_mode():
            results, filenames = model.inference_on_dir(input_dir)
        if len(results) != 1 or len(filenames) != 1:
            raise ValueError("TerraTorch did not return one prediction")
        prediction = results[0]
        if hasattr(prediction, "detach"):
            prediction = prediction.detach().cpu().numpy()
        np.save(output_path, np.asarray(prediction), allow_pickle=False)
        Path(metadata_path).write_text(
            json.dumps({"filenames": [str(filename) for filename in filenames]}),
            encoding="utf-8",
        )
        return 0
    except Exception as exc:  # keep model/checkpoint internals out of API responses
        print(f"IBM Granite inference failed ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
