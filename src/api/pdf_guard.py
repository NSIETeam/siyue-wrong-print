"""Bound multipart bytes before parsing and bound synchronous PDF work per request."""
import asyncio
import tempfile
import threading
import time
from fastapi import HTTPException
from fastapi.routing import APIRoute
from starlette.responses import JSONResponse
from starlette.formparsers import MultiPartParser,MultiPartException
from src.pdf_runtime import bounded_request

UPLOAD_BODY_BYTES=52*1024*1024
UPLOAD_SECONDS=30
_uploads=threading.BoundedSemaphore(2)


class UploadBodyLimit:
    def __init__(self,app):self.app=app
    async def __call__(self,scope,receive,send):
        if scope['type']!='http' or not scope.get('path','').startswith('/api/') or scope.get('method') not in ('POST','PUT','PATCH'):
            return await self.app(scope,receive,send)
        upload=scope.get('path') in ('/api/documents/upload','/api/material-imports') and scope.get('method')=='POST'
        maximum=UPLOAD_BODY_BYTES if upload else 1024*1024
        async def reject(status,message):
            await JSONResponse({'detail':message},status_code=status)(scope,receive,send)
        headers=dict(scope.get('headers',[]));length=headers.get(b'content-length')
        if length:
            try:declared=int(length)
            except ValueError:return await reject(400,'上传长度格式无效')
            if declared<0:return await reject(400,'上传长度格式无效')
            if declared>maximum:return await reject(413,'上传请求超过52MiB总量上限（文件上限50MiB）' if upload else 'API请求超过1MiB上限')
        if upload and not _uploads.acquire(blocking=False):return await reject(503,'上传处理正忙，请等待并核对已有请求结果')
        try:
            # This owned spool closes even before the multipart parser is entered.
            with tempfile.SpooledTemporaryFile(max_size=1024*1024,mode='w+b') as body:
                received=0;deadline=time.monotonic()+(UPLOAD_SECONDS if upload else 10)
                while True:
                    try:event=await asyncio.wait_for(receive(),max(.001,deadline-time.monotonic()))
                    except asyncio.TimeoutError:return await reject(408,'上传接收超时，未进入PDF处理')
                    if event['type']=='http.disconnect':return
                    chunk=event.get('body',b'');received+=len(chunk)
                    if received>maximum:return await reject(413,'上传请求实际字节超过52MiB总量上限' if upload else 'API请求实际字节超过1MiB上限')
                    await asyncio.to_thread(body.write,chunk)
                    if not event.get('more_body',False):break
                if length and received!=declared:return await reject(400,'上传实际长度与声明不符')
                body.seek(0)
                finished=False
                async def replay():
                    nonlocal finished
                    if finished:return await receive()
                    chunk=await asyncio.to_thread(body.read,65536)
                    finished=body.tell()==received
                    return {'type':'http.request','body':chunk,'more_body':not finished}
                return await self.app(scope,replay,send)
        finally:
            if upload:_uploads.release()


class SafeMultipartParser(MultiPartParser):
    async def parse(self):
        try:return await super().parse()
        except BaseException:
            # Starlette closes these only for MultiPartException. Also close on
            # local disk/stream failures and cancellation before FormData exists.
            for handle in self._files_to_close_on_error:
                try:handle.close()
                except OSError:pass
            raise


class PdfRoute(APIRoute):
    def get_route_handler(self):
        original=super().get_route_handler()
        async def guarded(request):
            async def execute():
                with bounded_request() as budget:
                    async def disconnect():
                        while True:
                            event=await request.receive()
                            if event['type']=='http.disconnect':budget.cancelled.set();return
                    watcher=asyncio.create_task(disconnect())
                    try:return await original(request)
                    finally:
                        budget.cancelled.set()
                        watcher.cancel()
                        try:await watcher
                        except asyncio.CancelledError:pass
            if request.url.path in ('/api/documents/upload','/api/material-imports') and request.method=='POST':
                # Preparse with smaller limits; FastAPI then reuses request._form.
                try:
                    form=await SafeMultipartParser(request.headers,request.stream(),max_files=(8 if request.url.path=='/api/material-imports' else 1),max_fields=(4 if request.url.path=='/api/material-imports' else 3),max_part_size=64*1024).parse()
                except MultiPartException:raise HTTPException(400,'multipart字段、文件数量或字段长度无效；未进入PDF处理') from None
                request._form=form
                try:return await execute()
                finally:await form.close()
            await request.body()  # drain/cache before one disconnect consumer; never steal body events
            return await execute()
        return guarded
