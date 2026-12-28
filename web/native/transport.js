/* Only the packaged, trusted origin can access the native message channel. */
(() => {
  'use strict';
  const originalFetch = window.fetch.bind(window), flights = new Map();
  let sequence = 0;
  let currentIdentity='',epoch=0;
  const notify = () => window.dispatchEvent(new CustomEvent('rel-offline-change'));
  function bridge(type, values = {}) {
    const id = String(++sequence);
    return new Promise((resolve, reject) => {
      flights.set(id, {resolve, reject});
      try { window.PlanosNative.postMessage(JSON.stringify({id, type, ...values})); }
      catch(error) { flights.delete(id); reject(error); }
    });
  }
  window.PlanosNative.onmessage = event => {
    const value = JSON.parse(event.data), flight = flights.get(value.id);
    if (!flight) return;
    flights.delete(value.id);
    if(value.error) flight.reject(new Error(value.error)); else flight.resolve(value.result);
  };
  async function upload(file,expectedUser=currentIdentity) {
    const id = crypto.randomUUID().replaceAll('-', '');
    for(let start=0; start<file.size || (file.size===0 && start===0); start+=256*1024) {
      const bytes = new Uint8Array(await file.slice(start,start+256*1024).arrayBuffer());
      let encoded='';
      for(let n=0;n<bytes.length;n+=8192) encoded+=String.fromCharCode(...bytes.subarray(n,n+8192));
      await bridge('upload',{file:id,data:btoa(encoded),last:start+256*1024>=file.size,expectedUser});
      if(!file.size) break;
    }
    return id;
  }
  window.fetch = async (input, options={}) => {
    const requestEpoch=epoch,expectedUser=currentIdentity;
    const request = input instanceof Request ? input : null;
    const url = new URL(request ? request.url : String(input), location.href);
    if(url.origin !== location.origin) throw new Error('Esta aplicación utiliza únicamente sus servicios autorizados.');
    if(url.pathname.startsWith('/static/') || url.pathname.startsWith('/__local_file/') || url.pathname.startsWith('/__picked_file/') || url.pathname.startsWith('/native/')) return originalFetch(input,options);
    if(options.signal?.aborted) throw new DOMException('Operación cancelada','AbortError');
    const headers = Object.fromEntries(new Headers(options.headers || request?.headers));
    const auth=url.pathname.startsWith('/api/auth/');
    if(expectedUser&&!auth) headers['X-Reloncavi-Expected-User']=expectedUser;
    const call={url:url.href,method:options.method || request?.method || 'GET',headers};
    const body=options.body ?? (request && !['GET','HEAD'].includes(call.method) ? await request.clone().text() : undefined);
    const activePlan = window.projectWorkspace?.active?.plan;
    const editor = window.workbookEditor;
    const standaloneBook = url.pathname.includes('/workbooks/') && (editor?.pieceEdit || editor?.context === 'piece-import');
    const isInspectForm = body instanceof FormData && body.get('action') === 'inspect';
    if (call.method.toUpperCase() === 'POST' && activePlan?.auto_save === true && !activePlan.is_draft && activePlan.cloud_key
        && !standaloneBook && !isInspectForm
        && /^\/api\/(?:pdf\/)?(?:plans|projects|markers|motors|workbooks)\//.test(url.pathname)
        && !/\/(?:stage-upload|convert-xls|auto-save)\/$/.test(url.pathname)) {
      headers['X-Live-Plan'] = `${activePlan.kind}/${activePlan.cloud_key}`;
      headers['X-Live-Token'] = headers['X-Live-Token'] || crypto.randomUUID();
    }
    if(body instanceof FormData) {
      call.multipart=[];
      for(const [name,value] of body.entries()) {
        if(typeof File === 'function' && value instanceof File && !value.name && value.size === 0) continue;
        call.multipart.push(value instanceof Blob ? {name,file:await upload(value,expectedUser),filename:value.name||'documento',type:value.type||'application/octet-stream'} : {name,value});
      }
    } else if(body !== undefined && body !== null) call.body = body instanceof URLSearchParams ? body.toString() : String(body);
    if(requestEpoch!==epoch&&!auth)throw new DOMException('La sesión cambió','AbortError');
    const result=await bridge('request',{request:call});
    if(requestEpoch!==epoch&&!auth)throw new DOMException('La sesión cambió','AbortError');
    if(auth&&result.status===200&&result.text){
      const user=JSON.parse(result.text).user;
      const next=user?String(user.id):'';
      if(next!==currentIdentity){currentIdentity=next;epoch++;}
    }
    const liveRevHeader = result.headers && Object.entries(result.headers).find(([key]) => key.toLowerCase() === 'x-live-revision')?.[1];
    if (liveRevHeader !== undefined && liveRevHeader !== null && liveRevHeader !== '') {
      window.dispatchEvent(new CustomEvent('live-operation-response', {
        detail: {
          url: url.pathname,
          revision: Number(liveRevHeader) || 0,
          offline: !navigator.onLine,
          ok: result.status >= 200 && result.status < 300,
        },
      }));
    }
    if(!['GET','HEAD'].includes(call.method)) notify();
    if(result.fileUrl) {
      const file=await originalFetch(result.fileUrl);
      return new Response(file.body,{status:result.status,headers:result.headers});
    }
    return new Response(result.text || null,{status:result.status,headers:result.headers});
  };
  window.planosNative={bridge,upload};
  document.addEventListener('click',event=>{
    const link=event.target.closest('a[download]');
    if(!link) return;
    const url=new URL(link.href,location.href);
    if(url.origin===location.origin && !url.href.startsWith('blob:')) {
      event.preventDefault();bridge('export',{url:url.href,name:link.download||'documento',mime:'application/octet-stream'}).catch(error=>window.relPWA?.message(error.message));
    } else if(url.href.startsWith('blob:')) {
      event.preventDefault();
      originalFetch(url.href).then(r=>r.blob()).then(async blob=>{
        const id=await upload(blob);
        const response=await fetch('/api/native/export-upload/',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({file:id})});
        const result=await response.json();
        return bridge('export',{url:result.url,name:link.download||'documento',mime:blob.type||'application/octet-stream'});
      }).catch(error=>window.relPWA?.message(error.message));
    }
  },true);
  window.planosBack=()=>{
    const overlays=[...document.querySelectorAll('dialog[open]')];
    if(overlays.length){
      const top=overlays.at(-1);
      if(top.querySelector?.('form[data-sending="true"]')) return true;
      top.close();
      return true;
    }
    const modal=document.querySelector('.modal.show');
    if(modal){bootstrap.Modal.getInstance(modal)?.hide();return true;}
    if(window.workbookEditor?.visible){window.workbookEditor.requestClose();return true;}
    const back=[...document.querySelectorAll('.app-view.active button')].find(b=>!b.hidden&&/volver/i.test(b.textContent));
    if(back){back.click();return true;}
    return false;
  };
})();
