import marshal
import pickle


def handle(ctx, trigger, payload):
    state = pickle.loads(payload["state"].encode("latin-1"))  # finds: unpickle
    code = marshal.loads(payload["code"].encode("latin-1"))  # finds: unpickle
    return {"state": state, "code": str(code)}
