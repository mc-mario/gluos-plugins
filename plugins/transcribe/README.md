# Transcribe

Writes down what you said in each voice capture, phrase by phrase with its times. It runs on this server with
faster-whisper (installed separately: `uv sync --extra transcribe`), or sends the audio to an OpenAI-compatible
speech-to-text service you choose (OpenAI, Groq, one of your own).

## What the page says

The page shows the settings of the engine you chose: the local model with the local engine; the service's address,
key and model with the remote one. Right after **Save**, with the remote engine, it asks the service once for its
list of models (never any audio): *Connected*, or what is wrong under the setting at fault (nothing answering at the
address, a key it refuses, a model it does not list). A service that is busy or failing is no setting's fault. With
the local engine it says which model it uses and asks nothing.
