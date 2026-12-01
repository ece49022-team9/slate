import argparse
import os
import sys
from microwakeword import data, mixednet, model_train_eval, utils
from microwakeword.layers import modes


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--training_config", required=True)
    parser.add_argument("--weights", required=True)
    parser.add_argument("--tag", required=True)
    mixednet.model_parameters(parser)
    flags = parser.parse_args()

    config = model_train_eval.load_config(flags, mixednet)
    audio_processor = data.FeatureHandler(config)
    model = mixednet.model(flags, shape=config["training_input_shape"], batch_size=1)
    model.load_weights(os.path.join(config["train_dir"], flags.weights + ".weights.h5"))
    utils.convert_model_saved(
        model, config, flags.tag + "_saved", modes.Modes.STREAM_INTERNAL_STATE_INFERENCE
    )
    utils.convert_saved_model_to_tflite(
        config,
        audio_processor,
        os.path.join(config["train_dir"], flags.tag + "_saved"),
        os.path.join(config["train_dir"], flags.tag + "_tflite"),
        "stream_state_internal_quant.tflite",
        quantize=True,
    )


if __name__ == "__main__":
    main()
