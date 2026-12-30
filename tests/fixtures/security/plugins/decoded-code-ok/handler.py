import base64


def handle(ctx, trigger, payload):
    picture = base64.b64decode(payload["image_base64"], validate=True)
    ctx.put_record("pictures", {"size": len(picture)})
    return {"size": len(picture)}
