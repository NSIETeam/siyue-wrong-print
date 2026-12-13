"""Explicit multi-PDF / multi-class import. No public or device access."""
import hashlib
import json
import uuid
from fastapi import APIRouter,Depends,File,Form,HTTPException,Request,UploadFile,Path as ApiPath
from typing import Annotated
from src.api.deps import get_conn
from src.api.pdf_guard import PdfRoute
from src.api.upload import MAX_BYTES
from src.db import lesson_materials

router=APIRouter(prefix='/api',tags=['整讲资料导入'],route_class=PdfRoute)


@router.post('/material-imports')
def import_materials(request:Request,klass_ids:str=Form(...),lesson_no:int=Form(...,gt=0,le=1000000),
                     source_kinds:str=Form(...),request_key:uuid.UUID=Form(...),files:list[UploadFile]=File(...),conn=Depends(get_conn)):
    try:
        try:ids=json.loads(klass_ids);kinds=json.loads(source_kinds)
        except ValueError:raise HTTPException(422,'班级和每份资料类别须为JSON列表') from None
        if (not isinstance(ids,list) or not 1<=len(ids)<=50
            or any(type(i) is not int or not 0<i<=9223372036854775807 for i in ids) or len(set(ids))!=len(ids)):
            raise HTTPException(422,'请选择1—50个不重复有效班级')
        if not isinstance(kinds,list) or not 1<=len(files)<=8 or len(kinds)!=len(files) or any(k not in ('pretest','classroom_test','other') for k in kinds):
            raise HTTPException(422,'每份PDF须且仅选择一个有效类别；每次1—8份，总请求不超过52MiB')
        tid=request.state.teacher['id']
        owned={r[0] for r in conn.execute('SELECT id FROM klass WHERE id=ANY(%s) AND owner_teacher_id=%s AND active AND siyue_klass_visible(id)',(ids,tid))}
        if owned!=set(ids):raise HTTPException(404,'部分班级不存在或无权限；全部未处理')
        items=[]
        for file,kind in zip(files,kinds):
            raw=file.file.read(MAX_BYTES+1)
            from src.api.upload import require_pdf_filename
            require_pdf_filename(file.filename or '')
            if len(raw)>MAX_BYTES:raise HTTPException(413,'单份文件超过50MiB上限')
            items.append((file.filename,kind,raw))
        # Name is a display input, not a dedup identity. A key with any changed
        # request inputs is rejected; a byte-identical retry returns the receipt.
        identity={'classes':sorted(ids),'lesson_no':lesson_no,'files':[
            {'sha256':hashlib.sha256(raw).hexdigest(),'kind':kind,'name':name} for name,kind,raw in items]}
        rh=hashlib.sha256(json.dumps(identity,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        old=conn.execute('SELECT request_hash,response FROM lesson_import_request WHERE teacher_id=%s AND request_key=%s',(tid,request_key)).fetchone();conn.commit()
        if old:
            # Recheck current ownership under the same short admission locks;
            # a class may have been transferred since the initial form check.
            return lesson_materials.admit(conn,tid,ids,lesson_no,request_key,rh,[])
        prepared=lesson_materials.prepare(conn,tid,items)
        return lesson_materials.admit(conn,tid,ids,lesson_no,request_key,rh,prepared)
    finally:
        for file in files:file.file.close()


@router.delete('/sessions/{session_id}/materials/{document_id}')
def remove_material(request:Request,
                    session_id:Annotated[int,ApiPath(gt=0,le=9223372036854775807)],
                    document_id:Annotated[int,ApiPath(gt=0,le=9223372036854775807)],
                    conn=Depends(get_conn)):
    # Only the server-authenticated teacher is supplied. Classroom ownership and
    # its current visibility are rechecked under the same publication lock.
    return lesson_materials.remove(conn,request.state.teacher['id'],session_id,document_id)
