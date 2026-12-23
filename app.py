import gradio as gr
from a2wsgi import WSGIMiddleware
from fastapi import FastAPI
from UI.serversoul import app as flask_app

fastapi_app = FastAPI()
fastapi_app.mount("/", WSGIMiddleware(flask_app))
demo = gr.Blocks()
app = gr.mount_gradio_app(fastapi_app, demo, path="/_gradio")
