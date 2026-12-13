"""Bounded local PDF workers for API requests; no queue, network or database in child."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from src.content_files import ContentError


@dataclass(frozen=True)
class Limits:
    pages: int = 200
    edge_pt: int = 2400
    pixels: int = 8_000_000
    output_bytes: int = 128 * 1024 * 1024
    questions: int = 800
    seconds: int = 60
    request_seconds: int = 90
    jobs: int = 2
    memory_mb: int = 1024


def limits():
    values={}
    for key,default in asdict(Limits()).items():
        raw=os.environ.get('SIYUE_PDF_'+key.upper(),str(default))
        try:value=int(raw)
        except ValueError:raise RuntimeError('PDF资源配置必须为正整数') from None
        if value<=0 or value>default*4:raise RuntimeError('PDF资源配置超出允许范围')
        values[key]=value
    return Limits(**values)


class PdfResourceError(ContentError):
    def __init__(self,message,status=422):super().__init__(message);self.status=status


@dataclass
class Budget:
    deadline: float
    cancelled: threading.Event


_context=ContextVar('siyue_pdf_budget',default=None)
_gate_lock=threading.Lock()
_gates={}
WORKER=Path(__file__).with_name('pdf_worker.py').resolve()
OPERATIONS=('validate','visible','preview','crop','manifest','extract','freeze','compose','bundle','review')


def enabled():return _context.get() is not None


@contextmanager
def bounded_request():
    budget=Budget(time.monotonic()+limits().request_seconds,threading.Event())
    token=_context.set(budget)
    try:yield budget
    finally:_context.reset(token)


def _terminate(process):
    if process.poll() is None:
        try:
            if os.name=='posix':os.killpg(process.pid,signal.SIGTERM)
            else:process.terminate()
        except ProcessLookupError:pass
        except PermissionError as error:
            # A departing macOS process group may no longer accept a signal
            # before waitpid observes the child's exit. Only a confirmed exit
            # permits cleanup; a live, unsignallable child must still fail.
            try:process.wait(timeout=.5)
            except subprocess.TimeoutExpired:raise error
            return
        try:process.wait(timeout=.5)
        except subprocess.TimeoutExpired:
            try:
                if os.name=='posix':os.killpg(process.pid,signal.SIGKILL)
                else:process.kill()
            except ProcessLookupError:pass
    process.wait(timeout=2)


def ensure_output_space(path):
    directory=Path(path).resolve()
    while not directory.exists():directory=directory.parent
    # Leave 1GiB for OS/database/other sites; not a filesystem quota or backup.
    if shutil.disk_usage(directory).free<max(1024**3,limits().output_bytes*2):
        raise PdfResourceError('文件空间不足安全余量，未开始生成；请管理员核对保留文件与备份',503)


def resident_bytes(process):
    """Bound RSS between polls. Native OS address-space cap additionally on Linux.

    macOS rejects the requested setrlimit DATA/AS values, so it uses RSS polling;
    transient allocations between polls are not a hard sandbox guarantee.
    """
    if process.poll() is not None:return 0
    try:
        if sys.platform.startswith('linux'):
            return int(Path(f'/proc/{process.pid}/statm').read_text().split()[1])*os.sysconf('SC_PAGE_SIZE')
        if sys.platform=='darwin':
            import ctypes
            lib=ctypes.CDLL('/usr/lib/libproc.dylib')
            buf=ctypes.create_string_buffer(4096)
            size=lib.proc_pidinfo(process.pid,4,0,ctypes.byref(buf),len(buf))
            if size>=16:return ctypes.cast(buf,ctypes.POINTER(ctypes.c_uint64))[1]
        if process.poll() is not None:return 0
    except (OSError,ValueError,IndexError):
        if process.poll() is not None:return 0
    if sys.platform=='darwin' or sys.platform.startswith('linux'):
        # RSS can disappear during exit before a nonblocking poll sees it.
        # Reap once within a fixed bound; never accept an unmeasured live worker
        # or rerun its PDF operation to conceal a failed sample.
        try:process.wait(timeout=.05)
        except subprocess.TimeoutExpired:pass
        else:return 0
    raise PdfResourceError('当前平台无法核对PDF处理内存，已停止处理；请管理员核查',503)


def run(operation,args=None,blobs=None):
    if operation not in OPERATIONS:raise ValueError('Unsupported PDF operation')
    policy=limits();budget=_context.get() or Budget(time.monotonic()+policy.seconds,threading.Event())
    with _gate_lock:gate=_gates.setdefault(policy.jobs,threading.BoundedSemaphore(policy.jobs))
    if not gate.acquire(blocking=False):raise PdfResourceError('PDF处理正忙，请等待当前请求结束后核对结果',503)
    process=None;directory=None
    try:
        if budget.cancelled.is_set() or time.monotonic()>=budget.deadline:raise PdfResourceError('PDF处理已停止；请先核对上传/任务状态',504)
        ensure_output_space(tempfile.gettempdir())
        directory=Path(tempfile.mkdtemp(prefix='siyue-pdf-')).resolve();directory.chmod(0o700)
        if directory:
            total=0
            for name,data in (blobs or {}).items():
                if Path(name).name!=name:raise ValueError('Invalid internal PDF input name')
                total+=len(data)
                if total>policy.output_bytes:raise PdfResourceError('PDF输入总量超出处理上限，请人工核对或拆分源文件')
                (directory/name).write_bytes(data)
            (directory/'request.json').write_text(json.dumps({'operation':operation,'args':args or {},'limits':asdict(policy)}))
            environment={'PATH':os.defpath,'HOME':str(directory),'TMPDIR':str(directory),'PYTHONDONTWRITEBYTECODE':'1'}
            process=subprocess.Popen([sys.executable,'-I','-B',str(WORKER),operation,str(directory)],
                env=environment,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                start_new_session=os.name=='posix')
            deadline=min(budget.deadline,time.monotonic()+policy.seconds)
            while process.poll() is None:
                if resident_bytes(process)>policy.memory_mb*1024*1024:
                    _terminate(process)
                    raise PdfResourceError('PDF处理内存超过上限，处理已停止；请人工核对输入')
                if budget.cancelled.is_set() or time.monotonic()>=deadline:
                    _terminate(process)
                    raise PdfResourceError('PDF处理超时或连接已结束，处理进程已停止；请先核对状态',504)
                try:process.wait(timeout=.1)
                except subprocess.TimeoutExpired:pass
            result_path=directory/'result.json'
            if process.returncode or not result_path.is_file() or result_path.stat().st_size>4*1024*1024:
                raise PdfResourceError('PDF处理未完成，未发布文件；请保留任务编号核查')
            result=json.loads(result_path.read_text())
            if not result.get('ok'):raise PdfResourceError(result.get('error','PDF处理失败'))
            output=directory/'output.bin'
            if output.is_file():
                if output.stat().st_size>policy.output_bytes:raise PdfResourceError('PDF输出超出处理上限')
                result['data']=output.read_bytes()
            return result
    finally:
        try:
            if process is not None and process.poll() is None:_terminate(process)
        finally:
            # Never remove inputs/outputs while a child may still be using them.
            # Failure to reap preserves the private directory for investigation.
            if directory is not None and (process is None or process.poll() is not None):shutil.rmtree(directory)
            if process is None or process.poll() is not None:gate.release()
            # An unreaped child retains this slot; do not grow active work after OS failure.


def question_from_worker(row):
    """Only trusted worker output, never a client-provided manifest bypass."""
    from src.models import Question,CropRegion
    fields={key:value for key,value in row.items() if key in Question.__dataclass_fields__}
    meta=row.get('crop_metadata',{})
    fields['crop']=CropRegion(*row['crop'],cross_page=meta.get('cross_page',False),extra_pages=meta.get('extra_pages',[]))
    return Question(**fields)


def compose(questions,student,ratio,overrides,output,*,render_version='legacy-v1',lesson_label=None):
    rows=[];blobs={}
    for index,question in enumerate(questions):
        row=question.to_dict();row['render_page']=question.render_page;row['render_rect']=question.render_rect
        if question.render_pdf is not None:
            name=f'frozen-{index}.bin';blobs[name]=question.render_pdf;row['frozen_input']=name
        rows.append(row)
    if len(rows)>limits().questions:raise PdfResourceError('题目数量超过处理上限，未生成可执行PDF')
    result=run('compose',{'questions':rows,'student':student,'ratio':ratio,'overrides':overrides,'output':str(output),
                          'render_version':render_version,'lesson_label':lesson_label},blobs)['result']
    for page in result.get('page_plan',[]):
        page['questions']=[question_from_worker(row) for row in page.get('questions',[])]
    return result
