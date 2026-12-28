# MediaHubMM Edge TTS web

This is a standalone version of the MediaHubMM web workspace. It includes
Thiha and Nilar as Edge TTS voices and retains the Gemini option.
Each subtitle segment is synthesized separately and passed to Smart Sync.

## Run locally

Install Python 3.12, then run:

    python -m pip install -r requirements.txt
    python server.py

Open http://localhost:8080 . Internet access is required. The selected
dialogue is sent to Microsoft's online speech service.

## Online hosting

Deploy this directory as a Python web service with build command
`pip install -r requirements.txt` and start command `python server.py`.
The host supplies PORT. The app and TTS endpoint must run on the same origin.
Use the resulting HTTPS address as the MediaHubMM web app. Blogger cannot
run Python; a Blogger page can link to this hosted address.

The edge-tts library is unofficial. Availability and service limits can
change. Check the host's costs and service terms before public deployment.
This starter is intended for testing. Public multi-user operation needs
capacity planning and production hosting.
