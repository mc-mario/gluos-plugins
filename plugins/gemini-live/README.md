# Gemini Live

Talk to Gluos by voice through Google's Gemini Live. Your voice goes from this server to Google with your
Gemini API key; the key never reaches your phone or browser.

## Set it up

Make a key in [Google AI Studio](https://aistudio.google.com/apikey) (*Get API key*), paste it in Settings,
Plugins, Gemini Live, and turn the plugin on. The model, its API version (under *More*), the voice and the
language can stay as they are.

## What the page says

Right after **Save**, the page asks Gemini once for the model you chose, with your key: *Connected* when Gemini
takes the key and knows the model. A key it refuses is shown under the key, with where to make one; a model it does
not know, or one that does not talk live, under the model. If Gemini does not answer, or the key has no quota left
just now, the page says so and blames no setting. The check opens no call and sends no voice. It cannot tell
whether a voice is known: a call does.
