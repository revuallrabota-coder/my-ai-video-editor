"""Bounded local CLIP frame search for supported nail-video visual directions.
Only public model weights are downloaded; source footage stays on the runner.
"""
import json
import subprocess
import sys

PROMPTS={
    "open_bottle":"close up of a hand unscrewing a gel nail polish bottle, pulling the brush out of the open bottle",
    "apply_polish":"a manicure brush applying gel nail polish to a fingernail",
    "colors":"close up of colorful gel nail polish swatches, different shades and bottles",
    "brush":"macro of nail polish brush with thick glossy gel polish dripping from the brush",
    "nails":"close up of finished manicured fingernails",
}
NEGATIVE=["a person talking to a camera","a table and miscellaneous objects",
          "a closed nail polish bottle standing on a table","a blurred or empty scene"]

def choose_visual_start(path,label,seconds,duration):
    if label not in PROMPTS:return None
    try:
        result=subprocess.run([sys.executable,__file__,str(path),label,str(seconds),str(duration)],
            capture_output=True,text=True,timeout=240,check=True)
        answer=json.loads(result.stdout)
        start=answer.get("start")
        return float(start) if isinstance(start,(int,float)) and 0<=start<duration else None
    except (OSError,ValueError,subprocess.SubprocessError):
        return None

def find_scene(path,label,seconds,duration):
    import os
    os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT","25")
    os.environ.setdefault("HF_HUB_ETAG_TIMEOUT","10")
    import numpy as np
    import onnxruntime as ort
    from tokenizers import Tokenizer
    from huggingface_hub import hf_hub_download
    repo="Xenova/clip-vit-base-patch32"
    model=hf_hub_download(repo,"onnx/model_quantized.onnx")
    tokenizer=Tokenizer.from_file(hf_hub_download(repo,"tokenizer.json"))
    tokenizer.enable_padding(pad_id=49407,pad_token="<|endoftext|>")
    tokenizer.enable_truncation(max_length=77)
    encoded=tokenizer.encode_batch([PROMPTS[label]]+NEGATIVE)
    ids=np.asarray([x.ids for x in encoded],dtype=np.int64)
    mask=np.asarray([x.attention_mask for x in encoded],dtype=np.int64)
    step=max(0.8,duration/40)
    # Sample low-resolution frames throughout the clip, not just its beginning.
    vf=f"fps=1/{step:.6f},scale=224:224:force_original_aspect_ratio=increase,crop=224:224"
    raw=subprocess.check_output(["ffmpeg","-v","error","-threads","2","-i",path,
        "-an","-vf",vf,"-frames:v","40","-f","rawvideo","-pix_fmt","rgb24","-"],timeout=100)
    count=len(raw)//(224*224*3)
    if not count:return None
    images=np.frombuffer(raw,dtype=np.uint8).reshape(count,224,224,3)
    images=images.astype(np.float32)/255
    images=(images-np.asarray([.48145466,.4578275,.40821073],dtype=np.float32))/np.asarray([.26862954,.26130258,.27577711],dtype=np.float32)
    images=images.transpose(0,3,1,2)
    options=ort.SessionOptions()
    options.intra_op_num_threads=2
    options.inter_op_num_threads=1
    session=ort.InferenceSession(model,sess_options=options,providers=["CPUExecutionProvider"])
    names={x.name for x in session.get_inputs()}
    outputs=[x.name for x in session.get_outputs()]
    scores=[]
    for i in range(0,count,4):
        batch=images[i:i+4]
        feeds={"pixel_values":batch,"input_ids":ids,"attention_mask":mask}
        data=dict(zip(outputs,session.run(None,{k:v for k,v in feeds.items() if k in names})))
        logits=data.get("logits_per_image")
        if logits is None:
            image=data.get("image_embeds"); text=data.get("text_embeds")
            if image is None or text is None:return None
            image=image/np.maximum(1e-8,np.linalg.norm(image,axis=1,keepdims=True))
            text=text/np.maximum(1e-8,np.linalg.norm(text,axis=1,keepdims=True))
            logits=100*(image@text.T)
        for row in logits:
            scores.append(float(row[0]-max(row[1:])))
    best=int(np.argmax(scores))
    # A frame-ranking model cannot reliably identify a precise action.
    # Reject uncertain matches rather than pretending the scene was found.
    if scores[best]<0.5:return None
    center=(best+.5)*step
    return max(0.,min(max(0.,duration-seconds),center-seconds*.5))

if __name__=="__main__":
    try:
        print(json.dumps({"start":find_scene(sys.argv[1],sys.argv[2],float(sys.argv[3]),float(sys.argv[4]))}))
    except Exception:
        print(json.dumps({"start":None}))
