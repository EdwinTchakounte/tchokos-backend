"""Service des fichiers média avec prise en charge de « Range ».

``django.views.static.serve`` renvoie toujours le fichier entier : Safari (iPhone)
refuse alors de lire les vidéos, et avancer dans la vidéo est impossible ailleurs.
"""
import re

from django.conf import settings
from django.http import HttpResponse, StreamingHttpResponse
from django.views.static import serve

_CHUNK = 64 * 1024


def _read(stream, remaining):
    with stream:
        while remaining > 0 and (chunk := stream.read(min(_CHUNK, remaining))):
            remaining -= len(chunk)
            yield chunk


def media_serve(request, path):
    response = serve(request, path, document_root=settings.MEDIA_ROOT)
    if response.status_code != 200 or not hasattr(response, "file_to_stream"):
        return response
    response["Accept-Ranges"] = "bytes"
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers.get("Range", "").strip())
    if not match or not any(match.groups()):
        return response

    size = int(response["Content-Length"])
    first, last = match.groups()
    if first:
        start, end = int(first), min(int(last or size - 1), size - 1)
    else:  # « bytes=-500 » : les 500 derniers octets
        start, end = max(0, size - int(last)), size - 1
    if start > end:
        response.file_to_stream.close()
        return HttpResponse(status=416, headers={"Content-Range": f"bytes */{size}"})

    stream = response.file_to_stream
    stream.seek(start)
    partial = StreamingHttpResponse(
        _read(stream, end - start + 1), status=206, content_type=response["Content-Type"]
    )
    partial["Accept-Ranges"] = "bytes"
    partial["Content-Range"] = f"bytes {start}-{end}/{size}"
    partial["Content-Length"] = str(end - start + 1)
    partial["Last-Modified"] = response["Last-Modified"]
    return partial
