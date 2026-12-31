# Local model

Cherry's primary model is `lmstudio/gemma4-26b`. LM Studio answers `400 No models loaded` when that model is not in memory, and OpenClaw records the failure as `format` and falls back to OpenAI.

This plugin loads Gemma before a turn, with a 32,768 context so a normal Cherry prompt fits. A LaunchAgent does the same at login and every 15 minutes, so the first message of the day is not the one that pays the load.

Gemma 4 thinks by default and can spend the whole reply in `reasoning_content`, which OpenClaw treats as an empty answer and falls back. Install sets `models.providers.lmstudio` model `gemma4-26b` `params.extra_body.reasoning_effort` to `none`.

`llama-server` keeps up to 8 GB of old prompts in memory by default, on top of the model itself. Install adds a LaunchAgent, `com.tyler.lmstudio-env`, that sets `LLAMA_ARG_CACHE_RAM=2048` at login to cap that at 2 GB. LM Studio reads it only when it starts, so quit and reopen the app after a change. Install also sets LM Studio's saved default context for Gemma to 32,768, because LM Studio can load the model by itself when a request arrives.

If the weights on `/Volumes/2TB` are missing, it does nothing and the OpenAI fallback stays in place.
