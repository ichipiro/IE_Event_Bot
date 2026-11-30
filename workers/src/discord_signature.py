"""Discord が署名したバイト列を Workers の Web Crypto で検証する。"""


async def verify_ed25519(public_key: bytes, signature: bytes, message: bytes) -> bool:
    try:
        js = __import__("js")

        def buffer(data):
            array = js.Uint8Array.new(len(data))
            array.assign(data)
            return array

        usages = js.Array.new()
        usages.push("verify")
        subtle = js.crypto.subtle
        key = await subtle.importKey("raw", buffer(public_key), "Ed25519", False, usages)
        return bool(await subtle.verify("Ed25519", key, buffer(signature), buffer(message)))
    except Exception:
        return False
