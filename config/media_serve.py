"""Service des fichiers média avec prise en charge des requêtes Range (HTTP 206).

Les lecteurs vidéo (ExoPlayer, AVPlayer) demandent la vidéo par morceaux : sans
Range, avancer dans une vidéo servie localement échoue. En production, les vidéos
passent par le CDN (CloudFront), qui gère Range nativement.
"""

import mimetypes
import os
import re

from django.http import FileResponse, Http404, HttpResponse, StreamingHttpResponse
from django.utils._os import safe_join
from django.views.static import serve

RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
CHUNK = 64 * 1024


def _iter_file(path, start, length):
    with open(path, "rb") as fh:
        fh.seek(start)
        remaining = length
        while remaining > 0:
            data = fh.read(min(CHUNK, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data


def serve_media(request, path, document_root):
    range_header = request.headers.get("Range", "").strip()
    if not range_header:
        response = serve(request, path, document_root=document_root)
        if isinstance(response, FileResponse):
            response["Accept-Ranges"] = "bytes"
        return response

    try:
        full_path = safe_join(document_root, path)  # bloque ../ et les chemins absolus
    except ValueError:
        raise Http404 from None
    if not os.path.isfile(full_path):
        raise Http404

    size = os.path.getsize(full_path)
    match = RANGE_RE.match(range_header)
    if not match or (not match.group(1) and not match.group(2)):
        return _unsatisfiable(size)
    first, last = match.group(1), match.group(2)
    if first:
        start = int(first)
        end = min(int(last), size - 1) if last else size - 1
    else:  # bytes=-N : les N derniers octets
        start = max(size - int(last), 0)
        end = size - 1
    if start >= size or start > end:
        return _unsatisfiable(size)

    length = end - start + 1
    content_type = mimetypes.guess_type(full_path)[0] or "application/octet-stream"
    response = StreamingHttpResponse(_iter_file(full_path, start, length), status=206, content_type=content_type)
    response["Content-Length"] = str(length)
    response["Content-Range"] = f"bytes {start}-{end}/{size}"
    response["Accept-Ranges"] = "bytes"
    return response


def _unsatisfiable(size):
    response = HttpResponse(status=416)
    response["Content-Range"] = f"bytes */{size}"
    return response
