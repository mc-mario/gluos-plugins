import json
import pickle


def handle(ctx, trigger, payload):
    return {"state": json.loads(payload["state"]), "size": len(pickle.dumps(payload))}
