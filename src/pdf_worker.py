"""Private fixed-operation PDF worker. Receives no credentials and opens no database."""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def execute(operation,args,directory,policy):
    import pymupdf
    from src.content_files import validate_pdf_bytes,visible_box,freeze_question
    from src.pdf_runtime import question_from_worker
    data=lambda:(directory/'input.bin').read_bytes()
    if operation=='validate':
        raw=data();validate_pdf_bytes(raw,single=args.get('single',False))
        with pymupdf.open(stream=raw,filetype='pdf') as doc:
            for page in doc:page.rect
            if args.get('crop_regions') is not None:
                from src.models import CropRegion
                regions=args['crop_regions']
                if not regions or [r[0] for r in regions]!=list(range(len(regions))):
                    raise ValueError('裁切区域登记不完整，技术上不可打印')
                for seq,pi,y0,y1 in regions:CropRegion(pi,y0,y1).validate(doc)
            return {'pages':len(doc)}
    if operation=='visible':return {'rect':visible_box(data(),args.get('page',0),args.get('clip'))}
    if operation=='preview':
        raw=data();validate_pdf_bytes(raw,single=True);box=visible_box(raw)
        with pymupdf.open(stream=raw,filetype='pdf') as doc:
            rect=doc[0].rect;clip=pymupdf.Rect(0,0,rect.width,min(rect.height,box[3]+12));scale=args['width']/rect.width
            if clip.width*clip.height*scale*scale>policy['pixels']:raise ValueError('预览像素超过处理上限，需人工核验版式')
            (directory/'output.bin').write_bytes(doc[0].get_pixmap(matrix=pymupdf.Matrix(scale,scale),clip=clip).tobytes('png'))
        return {}
    if operation=='crop':
        from src.models import CropRegion
        with pymupdf.open(stream=data(),filetype='pdf') as source,pymupdf.open() as one:
            crop=CropRegion(*args['crop']);crop.validate(source);rect=source[crop.page_idx].rect
            page=one.new_page(width=rect.width,height=crop.height)
            page.show_pdf_page(page.rect,source,crop.page_idx,clip=pymupdf.Rect(0,crop.y_start,rect.width,crop.y_end))
            (directory/'output.bin').write_bytes(one.tobytes(garbage=3,deflate=True))
        return {}
    if operation=='manifest':
        from src.question_manifest import read_questions
        return {'questions':[q.to_dict() for q in read_questions(args['path'])]}
    if operation=='extract':
        from src.import_pdf import import_pdf
        return {'result':import_pdf(args['source'],output_dir=args['output'],source_type=args.get('source_type','PDF'),
            source_file=args.get('source_file',''),source_sha=args.get('source_sha',''))}
    if operation=='review':
        from src.review_detection import inspect_document
        return {'results':inspect_document(args['source'],args['source_sha256'],args['questions'])}
    if operation=='freeze':
        question=question_from_worker(args['question']);freeze_question(question)
        (directory/'output.bin').write_bytes(question.render_pdf)
        return {'render_page':question.render_page,'render_rect':question.render_rect,'asset_sha256':question.asset_sha256,
                'asset_bytes':question.asset_bytes,'content_height_pt':question.content_height_pt,'template_height':question.template_height}
    if operation=='compose':
        from src.composers import compose_student_pdf
        questions=[]
        for row in args['questions']:
            question=question_from_worker(row)
            if row.get('frozen_input'):
                name=row['frozen_input']
                if Path(name).name!=name:raise ValueError('Invalid frozen input')
                question.render_pdf=(directory/name).read_bytes();question.render_rect=row['render_rect'];question.render_page=row['render_page']
            questions.append(question)
        result=compose_student_pdf(questions,args['student'],args['ratio'],args['overrides'],args['output'],
                                   render_version=args.get('render_version','legacy-v1'),lesson_label=args.get('lesson_label'))
        return {'result':result}
    if operation=='bundle':
        from src.content_files import ContentError
        manifest=[]
        with pymupdf.open() as final:
            for student in args['students']:
                name=student['input']
                if Path(name).name!=name:raise ContentError('合成输入名称无效')
                raw=(directory/name).read_bytes();validate_pdf_bytes(raw)
                with pymupdf.open(stream=raw,filetype='pdf') as original:
                    if len(original)!=student['pages']:raise ContentError('学生PDF页数不一致')
                    for copy in range(args['copies']):
                        start=len(final)+1
                        final.insert_pdf(original)
                        # Each student AND each copy starts on a front side.
                        blank=len(original)%2==1
                        if blank:final.new_page(width=595,height=842)
                        if len(final)>policy['pages']:raise ContentError('合成PDF超过页数上限，请减少本次学生或份数；未发布半成品')
                        manifest.append({'student_id':student['student_id'],'copy':copy+1,'start_page':start,
                                         'content_pages':len(original),'blank_back':blank,'end_page':len(final)})
            if not len(final):raise ContentError('没有可合成内容')
            raw=final.tobytes(garbage=3,deflate=True)
            if len(raw)>policy['output_bytes']:raise ContentError('合成PDF超过文件上限')
            (directory/'output.bin').write_bytes(raw)
            return {'pages':len(final),'manifest':manifest}
    raise ValueError('Unsupported PDF operation')


def main():
    directory=Path(sys.argv[2]).resolve();request=json.loads((directory/'request.json').read_text());policy=request['limits']
    if request['operation']!=sys.argv[1]:raise ValueError('Operation mismatch')
    # Child only. No effect on API process. Mac/Linux limits require platform validation.
    import resource
    resource.setrlimit(resource.RLIMIT_CPU,(policy['seconds']+2,policy['seconds']+3))
    resource.setrlimit(resource.RLIMIT_FSIZE,(policy['output_bytes'],policy['output_bytes']))
    resource.setrlimit(resource.RLIMIT_NOFILE,(128,128))
    if sys.platform.startswith('linux'):resource.setrlimit(resource.RLIMIT_AS,(policy['memory_mb']*1024**2,policy['memory_mb']*1024**2))
    # macOS memory is supervised by parent RSS polling; setrlimit DATA/AS fails there.
    for key,value in policy.items():os.environ['SIYUE_PDF_'+key.upper()]=str(value)
    # Defense for this trusted fixed-operation workflow, not an OS sandbox for native code.
    import socket,subprocess
    def no_external(*args,**kwargs):raise RuntimeError('External operation disabled in PDF worker')
    socket.socket.connect=no_external;socket.socket.connect_ex=no_external;socket.getaddrinfo=no_external
    subprocess.Popen=no_external;os.system=no_external;os.popen=no_external
    try:result={'ok':True,**execute(sys.argv[1],request['args'],directory,policy)}
    except Exception as error:
        # Source text, file paths, credentials and Python exception details never leave child.
        from src.content_files import ContentError
        result={'ok':False,'error':str(error) if isinstance(error,ContentError) else 'PDF格式、几何或处理资源不符合要求；未发布文件，请人工核对'}
    (directory/'result.json').write_text(json.dumps(result,default=lambda obj:obj.to_dict()))


if __name__=='__main__':main()
