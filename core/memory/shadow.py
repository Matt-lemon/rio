"""Bounded, best-effort shadow retrieval. Never participates in reply selection."""
import hashlib,json,os,queue,stat,threading,time,uuid
from pathlib import Path
import httpx
from core.state_lock import private_file_lock

class ShadowRecorder:
    def __init__(self,url,log_path,timeout=2,capacity=16):
        self.url=url.rstrip('/');self.path=Path(log_path);self.timeout=timeout
        self.queue=queue.Queue(maxsize=capacity);self.run_id=uuid.uuid4().hex;self.dropped=0;self.write_errors=0
        self.thread=threading.Thread(target=self._run,name='rio-memory-shadow',daemon=True);self.thread.start()
    @staticmethod
    def compact(rows):return [{'id':str(r['id']),'rank':i+1,'score':float(r.get('score',0))} for i,r in enumerate(rows)]
    def submit(self,query,bge_rows,latency_ms,limit,cutoff):
        event={'query_id':hashlib.sha256(query.encode()).hexdigest(),'run_id':self.run_id,'time':time.time(),'bge':self.compact(bge_rows),'bge_latency_ms':latency_ms,'bge_cutoff':cutoff,'limit':limit}
        try:self.queue.put_nowait((query,event))
        except queue.Full:self.dropped+=1
    @staticmethod
    def _private_log(info):
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1
                or getattr(info,'st_file_attributes',0)&getattr(stat,'FILE_ATTRIBUTE_REPARSE_POINT',0)
                or (hasattr(os,'getuid') and (info.st_uid!=os.getuid() or info.st_mode&0o077))):
            raise ValueError('PRIVATE_SHADOW_LOG_REQUIRED')

    def _write(self,event):
        # Query/content are deliberately omitted. Rotation and append are
        # one cross-process critical section; neither follows linked files.
        if any(path.is_symlink() for path in self.path.absolute().parents):
            raise ValueError('PRIVATE_SHADOW_LOG_REQUIRED')
        self.path.parent.mkdir(parents=True,exist_ok=True)
        if any(path.is_symlink() for path in self.path.absolute().parents):
            raise ValueError('PRIVATE_SHADOW_LOG_REQUIRED')
        lock=self.path.with_name(self.path.name+'.lock')
        with private_file_lock(lock):
            previous=self.path.with_suffix('.previous.jsonl')
            try:
                info=self.path.lstat()
            except FileNotFoundError:
                info=None
            if info is not None:
                self._private_log(info)
                if info.st_size>10*1024**2:
                    try:self._private_log(previous.lstat())
                    except FileNotFoundError:pass
                    os.replace(self.path,previous)
            flags=os.O_WRONLY|os.O_CREAT|os.O_APPEND|getattr(os,'O_NOFOLLOW',0)|getattr(os,'O_NONBLOCK',0)
            fd=os.open(self.path,flags,0o600)
            with os.fdopen(fd,'a',encoding='utf-8') as stream:
                opened=os.fstat(stream.fileno())
                current=self.path.lstat()
                self._private_log(opened);self._private_log(current)
                if (opened.st_dev,opened.st_ino)!=(current.st_dev,current.st_ino):
                    raise ValueError('PRIVATE_SHADOW_LOG_REQUIRED')
                stream.write(json.dumps(event)+'\n')

    def _run(self):
        while True:
            query,event=self.queue.get()
            try:
                begin=time.perf_counter()
                with httpx.Client(timeout=self.timeout) as client:
                    response=client.post(self.url+'/search',json={'query':query,'limit':event['limit']})
                    response.raise_for_status();event['gemma']=self.compact(response.json()['results'])
                event['gemma_latency_ms']=(time.perf_counter()-begin)*1000;event['status']='ok'
            except Exception as error:
                event['status']='error';event['error_type']=type(error).__name__
                event['gemma_latency_ms']=(time.perf_counter()-begin)*1000
            event['dropped_total']=self.dropped
            event['log_write_errors_total']=self.write_errors
            try:self._write(event)
            except Exception:self.write_errors+=1
            finally:self.queue.task_done()
