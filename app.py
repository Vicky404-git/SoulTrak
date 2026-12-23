import gradio as gr
import uvicorn
from a2wsgi import WSGIMiddleware
from fastapi import FastAPI
from UI.serversoul import app as flask_app

try:
    import spaces
    from spaces import zero
except Exception:
    spaces = None
    zero = None

if spaces is not None:
    @spaces.GPU
    def _gpu_stub():
        return None
else:
    def _gpu_stub():
        return None

with gr.Blocks() as demo:
    btn = gr.Button(visible=False)
    btn.click(_gpu_stub)

demo.launch = lambda *args, **kwargs: None

fastapi_app = FastAPI()
fastapi_app.mount("/", WSGIMiddleware(flask_app))
app = gr.mount_gradio_app(fastapi_app, demo, path="/_gradio", ssr_mode=False)

if __name__ == "__main__":
    if zero is not None:
        try:
            zero.startup()
        except Exception:
            pass
    uvicorn.run(app, host="0.0.0.0", port=7860)
