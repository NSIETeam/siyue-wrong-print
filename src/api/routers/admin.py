"""Administrator-only account/routing metadata. Teaching permissions stay scoped."""
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.api.deps import get_conn
from src.db import admin

Id = Annotated[int, Field(strict=True, gt=0, le=9223372036854775807)]
PathId = Annotated[int, Path(gt=0, le=9223372036854775807)]


def require_admin(request: Request, response: Response, conn=Depends(get_conn)):
    """Current DB authority, never a client/JWT role claim. Hold through mutation."""
    response.headers['Cache-Control'] = 'no-store'
    claims = getattr(request.state, 'teacher_claims', None)
    identity = getattr(request.state, 'teacher', None)
    if not claims or not identity:
        raise HTTPException(403, '仅管理员可执行此操作')
    row = conn.execute('SELECT active,auth_version,is_admin FROM teacher WHERE id=%s FOR SHARE',
                       (identity['id'],)).fetchone()
    if not row or not row[0] or row[1] != claims['auth_version']:
        raise HTTPException(401, '教师身份已失效')
    if not row[2]:
        raise HTTPException(403, '仅管理员可执行此操作')


router = APIRouter(prefix='/api/admin', tags=['管理员'], dependencies=[Depends(require_admin)])


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class DeletionRestore(Strict):
    confirm: bool = Field(strict=True)
    reason: str = Field(min_length=3,max_length=512,pattern=r'.*\S.*')

    @field_validator('confirm')
    @classmethod
    def confirmed(cls,value):
        if not value:raise ValueError('请明确确认恢复目标')
        return value


class Password(Strict):
    password: str = Field(min_length=12, max_length=1024)


class TeacherCreate(Password):
    username: str = Field(min_length=1, max_length=128, pattern=r'.*\S.*')

    @field_validator('username')
    @classmethod
    def trim_username(cls, value):
        return value.strip()


class TeacherActive(Strict):
    active: bool = Field(strict=True)


class CampusCreate(Strict):
    code: str = Field(min_length=1, max_length=32, pattern=r'.*\S.*')
    name: str = Field(min_length=1, max_length=64, pattern=r'.*\S.*')

    @field_validator('code', 'name')
    @classmethod
    def trim(cls, value):
        return value.strip()


class BindingCreate(Strict):
    name: str = Field(min_length=1, max_length=128, pattern=r'.*\S.*')
    expected_queue: uuid.UUID


class KlassCreate(Strict):
    course_id: Id
    name: str = Field(min_length=1, max_length=128, pattern=r'.*\S.*')
    owner_teacher_id: Id
    default_campus_id: Id

    @field_validator('name')
    @classmethod
    def trim_name(cls, value):
        return value.strip()


class KlassUpdate(Strict):
    name: str | None = Field(default=None, min_length=1, max_length=128, pattern=r'.*\S.*')
    owner_teacher_id: Id | None = None
    default_campus_id: Id | None = None

    @field_validator('name')
    @classmethod
    def trim_name(cls, value):
        return value.strip() if value is not None else value

    @model_validator(mode='after')
    def explicit_values(self):
        if not self.model_fields_set or any(getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError('请提供明确的班级变更，不接受清空归属')
        return self


@router.get('/teachers')
def teachers(conn=Depends(get_conn)):
    return admin.teachers(conn)


@router.post('/teachers', status_code=201)
def create_teacher(body: TeacherCreate, conn=Depends(get_conn)):
    return admin.create_teacher(conn, body.username, body.password)


@router.patch('/teachers/{teacher_id}')
def activate_teacher(teacher_id: PathId, body: TeacherActive, conn=Depends(get_conn)):
    return admin.set_active(conn, teacher_id, body.active)


@router.post('/teachers/{teacher_id}/password')
def reset_password(teacher_id: PathId, body: Password, conn=Depends(get_conn)):
    return admin.reset_password(conn, teacher_id, body.password)


@router.get('/campuses')
def campuses(conn=Depends(get_conn)):
    return admin.campuses(conn)


@router.post('/campuses', status_code=201)
def create_campus(body: CampusCreate, conn=Depends(get_conn)):
    return admin.create_campus(conn, body.code, body.name)


@router.get('/devices')
def devices(conn=Depends(get_conn)):
    return admin.devices(conn)


@router.post('/campuses/{campus_id}/binding', status_code=201)
def issue_binding(campus_id: PathId, body: BindingCreate, conn=Depends(get_conn)):
    return admin.issue_binding(conn, campus_id, body.expected_queue, body.name)


@router.get('/courses')
def courses(conn=Depends(get_conn)):
    return admin.rows(conn, 'SELECT id,code,grade,term,track FROM course WHERE siyue_course_visible(id) ORDER BY id', (),
                      ('id', 'code', 'grade', 'term', 'track'))


@router.get('/klasses')
def klasses(conn=Depends(get_conn)):
    return admin.klasses(conn)


@router.post('/klasses', status_code=201)
def create_klass(body: KlassCreate, conn=Depends(get_conn)):
    return admin.create_klass(conn, body.course_id, body.name, body.owner_teacher_id, body.default_campus_id)


@router.patch('/klasses/{klass_id}')
def change_klass(klass_id: PathId, body: KlassUpdate, conn=Depends(get_conn)):
    return admin.update_klass(conn, klass_id, body.model_dump(exclude_unset=True))


@router.get('/unmapped')
def unmapped(conn=Depends(get_conn)):
    return admin.unmapped(conn)


@router.get('/archives')
def archives(conn=Depends(get_conn)):
    from src.db.history_archive import listing
    return listing(conn)


@router.get('/deletions')
def deletions(conn=Depends(get_conn)):
    from src.db.class_flow import listing
    return listing(conn)


@router.post('/deletions/{kind}/{object_id}/restore')
def restore_deletion(kind:str,object_id:PathId,body:DeletionRestore,request:Request,conn=Depends(get_conn)):
    from src.db.class_flow import restore
    return restore(conn,request.state.teacher['id'],kind,object_id,body.reason)
