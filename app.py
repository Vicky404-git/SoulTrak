import os
import gradio as gr
import uvicorn
from a2wsgi import WSGIMiddleware
from fastapi import FastAPI
from UI.serversoul import app as flask_app

fastapi_app = FastAPI()
fastapi_app.mount("/", WSGIMiddleware(flask_app))
demo = gr.Blocks()
app = gr.mount_gradio_app(fastapi_app, demo, path="/_gradio")

if __name__ == "__main__":
    port = int(os.environ.get("GRADIO_SERVER_PORT") or os.environ.get("PORT") or 7860)
    uvicorn.run(app, host="0.0.0.0", port=port)
