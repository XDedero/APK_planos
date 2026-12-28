/* Optional, plan-owned regions shared by the PDF and DXF workspaces. */
(() => {
    const byId=id=>document.getElementById(id);
    // getRandomValues also works in mobile WebViews served on a local network.
    const newId=()=>crypto.randomUUID?.() || '10000000-1000-4000-8000-100000000000'.replace(/[018]/g,c=>
        (Number(c) ^ crypto.getRandomValues(new Uint8Array(1))[0] & 15 >> Number(c)/4).toString(16));
    const svgNode=(name,attrs={})=>{
        const node=document.createElementNS('http://www.w3.org/2000/svg',name);
        for(const [key,value] of Object.entries(attrs)) node.setAttribute(key,value);
        return node;
    };
    function dialog(id,title,body) {
        const node=document.createElement('div'); node.id=id; node.className='modal fade'; node.tabIndex=-1;
        node.setAttribute('aria-labelledby',id+'Title');
        node.innerHTML=`<div class="modal-dialog modal-dialog-centered modal-dialog-scrollable"><div class="modal-content">
          <div class="modal-header"><h2 class="modal-title fs-5" id="${id}Title">${title}</h2><button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Cerrar"></button></div>
          <div class="modal-body">${body}<p class="small text-danger mt-2 mb-0" role="status"></p></div></div></div>`;
        document.body.append(node); return {node,modal:new bootstrap.Modal(node)};
    }
    const list=dialog('planSectorsModal','Sectores del plano',`
      <p class="small text-muted">Cada botón aparece en un solo sector. Para los botones antiguos sin una elección guardada, se usa el sector más pequeño que contiene su posición.</p>
      <div class="d-flex gap-2 mb-3"><button id="btnCreatePlanSector" class="btn btn-primary" type="button">Crear sector</button><button id="btnSectorBack" class="btn btn-outline-secondary" type="button" hidden>Todos los sectores</button></div>
      <div id="planSectorRows" class="sector-list"></div><div id="planSectorMembers" hidden></div>`);
    const settings=dialog('planSectorSettings','Crear sector',`
      <label class="form-label" for="sectorName">Nombre del sector</label>
      <input id="sectorName" class="form-control mb-3" maxlength="120" required>
      <label class="form-label" for="sectorShape">Forma</label>
      <select id="sectorShape" class="form-select mb-3"><option value="brush">Pincel libre</option><option value="polygon">Polígono de ocho puntos</option><option value="circle">Circular</option><option value="square">Cuadrada</option><option value="rectangle">Rectangular</option><option value="triangle">Triangular</option></select>
      <label class="form-label" for="sectorColor">Color del sector</label>
      <div class="d-flex gap-2 align-items-center mb-3"><input type="color" id="sectorColor" class="form-control form-control-color" value="#22c55e"><div id="sectorPalette" class="sector-palette"></div></div>
      <p class="small text-muted">Después podrás dibujar, mover, girar y cambiar el tamaño directamente sobre el plano.</p>
      <button id="btnStartSectorDrawing" type="button" class="btn btn-primary w-100">Dibujar en el plano</button>`);
    for(const color of ['#22c55e','#3b82f6','#eab308','#ef4444','#a855f7','#f97316']) {
        const button=document.createElement('button'); button.type='button';button.style.background=color;
        button.title=color;button.setAttribute('aria-label','Color '+color);button.onclick=()=>{byId('sectorColor').value=color;};
        byId('sectorPalette').append(button);
    }
    const dock=document.createElement('section');dock.className='sector-editor-dock';dock.hidden=true;
    dock.setAttribute('aria-label','Editar sector sobre el plano');
    dock.innerHTML=`<div class="sector-editor-dock-header" data-dock-drag title="Arrastra para mover el panel">
      <i class="bi bi-grip-vertical sector-editor-dock-grip" aria-hidden="true"></i>
      <strong id="sectorEditingName" class="text-break me-auto"></strong>
      <div class="sector-editor-dock-actions">
        <button id="btnSectorSave" type="button" class="btn btn-success btn-sm">Guardar sector</button>
        <button id="btnSectorCancel" type="button" class="btn btn-outline-secondary btn-sm">Cancelar</button>
        <button id="btnSectorDockToggle" type="button" class="sector-editor-dock-toggle" aria-expanded="true" aria-controls="sectorEditorDockBody" aria-label="Minimizar panel" title="Minimizar panel">−</button>
      </div>
    </div>
    <div id="sectorEditorDockBody" class="sector-editor-dock-body">
      <div id="sectorFigureTools" class="d-flex flex-wrap align-items-center gap-2 mt-2">
        <label id="sectorEditShapeField" class="small d-flex align-items-center gap-2">Forma <select id="sectorEditShape" class="form-select form-select-sm">
          <option value="circle">Círculo / óvalo</option><option value="square">Cuadrado</option><option value="rectangle">Rectángulo</option><option value="triangle">Triángulo</option>
        </select></label>
        <label class="small"><input type="checkbox" id="sectorKeepRatio"> Mantener proporciones</label>
      </div>
      <p id="sectorDrawingHint" class="small my-2" role="status"></p>
      <button type="button" id="btnSectorUndoPoint" class="btn btn-outline-secondary btn-sm mb-2" hidden>Deshacer punto</button>
      <div id="sectorPolygonTools" class="d-flex flex-wrap align-items-center gap-2 mb-2" hidden>
        <button type="button" id="btnSectorEditVertices" class="btn btn-outline-primary btn-sm" aria-pressed="true">Editar puntos</button>
        <button type="button" id="btnSectorPolygonTransform" class="btn btn-outline-primary btn-sm" aria-pressed="false">Mover / ajustar</button>
      </div>
      <div id="sectorBrushTools" class="d-flex flex-wrap align-items-center gap-2 mb-2" hidden>
        <button type="button" id="btnSectorPaint" class="btn btn-outline-primary btn-sm" aria-pressed="true">Pintar</button>
        <button type="button" id="btnSectorTransform" class="btn btn-outline-primary btn-sm" aria-pressed="false">Mover / ajustar</button>
        <button type="button" id="btnSectorUndo" class="btn btn-outline-secondary btn-sm">Deshacer trazo</button>
        <label class="small">Pincel <input type="range" id="sectorBrushWidth" min="4" max="120" value="30" aria-label="Grosor del pincel"></label>
      </div>
      <label class="small d-flex align-items-center gap-2">Color del sector <input type="color" id="sectorEditColor" class="form-control form-control-color"></label>
    </div>`;
    document.body.append(dock);
    const dockHeader=dock.querySelector('.sector-editor-dock-header');
    const dockBody=byId('sectorEditorDockBody');
    const dockToggle=byId('btnSectorDockToggle');
    let dockCollapsed=false,dockDrag=null,dockPosition=null;
    function applyDockPosition(left,top) {
        const rect=dock.getBoundingClientRect();
        const pad=8;
        const maxLeft=Math.max(pad,window.innerWidth-rect.width-pad);
        const maxTop=Math.max(pad,window.innerHeight-rect.height-pad);
        const clampedLeft=Math.round(Math.max(pad,Math.min(maxLeft,left)));
        const clampedTop=Math.round(Math.max(pad,Math.min(maxTop,top)));
        dockPosition={left:clampedLeft,top:clampedTop};
        dock.classList.add('is-dragged');
        dock.style.left=`${clampedLeft}px`;
        dock.style.top=`${clampedTop}px`;
        dock.style.right='auto';
        dock.style.bottom='auto';
    }
    function clampDockPosition() {
        if(dock.hidden||!dockPosition) return;
        applyDockPosition(dockPosition.left,dockPosition.top);
    }
    function syncDockCollapsed() {
        dock.classList.toggle('is-collapsed',dockCollapsed);
        dockBody.hidden=dockCollapsed;
        dockToggle.setAttribute('aria-expanded',String(!dockCollapsed));
        dockToggle.setAttribute('aria-label',dockCollapsed?'Maximizar panel':'Minimizar panel');
        dockToggle.title=dockCollapsed?'Mostrar opciones del sector':'Minimizar panel';
        dockToggle.textContent=dockCollapsed?'+':'−';
        clampDockPosition();
    }
    syncDockCollapsed();
    dockToggle.addEventListener('click',()=>{
        dockCollapsed=!dockCollapsed;
        syncDockCollapsed();
    });
    dockHeader.addEventListener('pointerdown',event=>{
        if(event.button!==0||!event.isPrimary||event.target.closest('button,input,select,label,a')) return;
        const rect=dock.getBoundingClientRect();
        event.preventDefault();
        event.stopPropagation();
        dockDrag={id:event.pointerId,offsetX:event.clientX-rect.left,offsetY:event.clientY-rect.top};
        dock.classList.add('is-dragging');
        dockHeader.setPointerCapture(event.pointerId);
    });
    dockHeader.addEventListener('pointermove',event=>{
        if(!dockDrag||event.pointerId!==dockDrag.id) return;
        event.preventDefault();
        event.stopPropagation();
        applyDockPosition(event.clientX-dockDrag.offsetX,event.clientY-dockDrag.offsetY);
    });
    const endDockDrag=event=>{
        if(!dockDrag||event.pointerId!==dockDrag.id) return;
        dockDrag=null;
        dock.classList.remove('is-dragging');
        if(dockHeader.hasPointerCapture(event.pointerId)) dockHeader.releasePointerCapture(event.pointerId);
    };
    dockHeader.addEventListener('pointerup',endDockDrag);
    dockHeader.addEventListener('pointercancel',endDockDrag);
    dockHeader.addEventListener('lostpointercapture',endDockDrag);
    window.addEventListener('resize',clampDockPosition);
    const legend=document.createElement('section');
    legend.className='plan-sector-legend';legend.hidden=true;
    legend.setAttribute('aria-label','Leyenda de sectores');
    const legendHeader=document.createElement('div');
    legendHeader.className='plan-sector-legend-header';
    const legendTitle=document.createElement('span');
    legendTitle.className='plan-sector-legend-title';
    legendTitle.textContent='Sectores';
    const legendToggle=document.createElement('button');
    legendToggle.type='button';
    legendToggle.className='plan-sector-legend-toggle';
    const legendList=document.createElement('ul');
    legendList.className='plan-sector-legend-list';
    legendList.setAttribute('role','listbox');
    legendList.setAttribute('aria-label','Etiquetas de sectores');
    legendHeader.append(legendTitle,legendToggle);
    legend.append(legendHeader,legendList);
    let current=null,layer=null,selecting=false,editing=null,gesture=null,vertexTap=null,saving=false,paint=false,polygonMode='vertices',memberSector=null,configTarget=null;
    let legendCollapsed=false,selectedLegendKey=null,drawnSignature='',legendSignature='',legendOutsidePress=null;
    const sectorGroupsByKey=new Map(),legendButtonsByKey=new Map(),legendSectorsByKey=new Map();
    const legendKeyOf=sector=>`${sector.name}\0${String(sector.color||'').toLowerCase()}`;
    function syncLegendCollapsed() {
        legend.classList.toggle('is-collapsed',legendCollapsed);
        legendList.hidden=legendCollapsed;
        legendToggle.setAttribute('aria-expanded',String(!legendCollapsed));
        legendToggle.setAttribute('aria-label',legendCollapsed?'Maximizar sectores':'Minimizar sectores');
        legendToggle.title=legendCollapsed?'Mostrar sectores':'Minimizar sectores';
        legendToggle.textContent=legendCollapsed?'+':'−';
    }
    syncLegendCollapsed();
    legendToggle.addEventListener('click',()=>{
        legendCollapsed=!legendCollapsed;
        syncLegendCollapsed();
    });
    const canAdd=()=>Boolean(current?.plan.permissions?.can_create_sectors ?? current?.plan.permissions?.can_assign);
    const editable=()=>Boolean(current?.plan.permissions?.can_edit_sectors);
    const selectable=()=>selecting && editable() && !editing && !saving && !current.isBusy?.() &&
        !current.viewer.placing && !current.viewer.moving;
    const valid=context=>context && appState.user && window.projectWorkspace?.active?.plan===context.plan;
    const clone=value=>JSON.parse(JSON.stringify(value));
    const status=(target,text)=>{target.node.querySelector('[role=status]').textContent=text;};
    function dimensions(context=current) {
        const viewer=context?.viewer;
        const width=context?.kind==='pdf'?viewer.baseViewport?.width:viewer?.initial?.width;
        const height=context?.kind==='pdf'?viewer.baseViewport?.height:viewer?.initial?.height;
        if(!width||!height) return null;
        const unit=Math.max(width,height)/1000;
        return {width:width/unit,height:height/unit,unit,page:context.kind==='pdf'?viewer.pageNumber:1};
    }
    function point(event) {
        const matrix=layer?.getScreenCTM();
        if(!matrix) return null;
        return new DOMPoint(event.clientX,event.clientY).matrixTransform(matrix.inverse());
    }
    function removeLayer() {layer?.remove();layer=null;}
    function ensureLayer() {
        const dims=dimensions();if(!dims) return false;
        const viewer=current.viewer;
        const host=current.kind==='pdf'?viewer.stage:viewer.svg;
        if(!host) return false;
        if(layer?.parentNode!==host) {
            removeLayer();layer=svgNode(current.kind==='pdf'?'svg':'g',{'class':'plan-sectors-layer','aria-label':'Sectores del plano'});
            if(current.kind==='pdf') host.insertBefore(layer,viewer.layer);
            else host.insertBefore(layer,host.querySelector('.motor-layer'));
        }
        if(current.kind==='pdf') {
            layer.setAttribute('viewBox',`0 0 ${dims.width} ${dims.height}`);
            layer.setAttribute('preserveAspectRatio','none');
        } else layer.setAttribute('transform',`translate(${viewer.initial.x} ${viewer.initial.y}) scale(${dims.unit})`);
        layer.classList.toggle('editing',Boolean(editing));
        return true;
    }
    function drawSector(sector,selected=false) {
        const group=svgNode('g',{'data-sector-id':sector.id,'class':'plan-sector',transform:`translate(${sector.x} ${sector.y}) rotate(${sector.rotation})`});
        if(selectable()) {
            group.classList.add('sector-selectable');
            group.setAttribute('tabindex','0');group.setAttribute('role','button');
            group.setAttribute('aria-label',`Seleccionar sector ${sector.name}`);
        }
        const content=svgNode('g',{'class':'sector-figure',transform:`scale(${sector.width} ${sector.height})`,fill:sector.color});
        if(sector.shape==='brush') {
            // One path paints overlapping strokes once, keeping opacity uniform.
            const path=svgNode('path',{d:(sector.strokes||[]).map(stroke=>stroke.length===1?`M ${stroke[0]} l .000001 0`:`M ${stroke.map(p=>p.join(' ')).join(' L ')}`).join(' '),
                fill:'none',stroke:sector.color,'stroke-width':sector.brush_size,'stroke-linecap':'round','stroke-linejoin':'round'});
            content.append(path);
        } else if(sector.shape==='circle') content.append(svgNode('circle',{r:.5}));
        else if(sector.shape==='triangle') content.append(svgNode('polygon',{points:'0,-.5 .5,.5 -.5,.5'}));
        else if(sector.shape==='polygon') content.append(svgNode('polygon',{points:sector.points.join(' ')}));
        else content.append(svgNode('rect',{x:-.5,y:-.5,width:1,height:1}));
        content.setAttribute('opacity',.3);group.append(content);
        if(!editing) {
            const key=legendKeyOf(sector);
            let entries=sectorGroupsByKey.get(key);
            if(!entries) {entries=[];sectorGroupsByKey.set(key,entries);}
            entries.push({sector,group});
        }
        if(selected) {
            const width=sector.width,height=sector.height;
            const pixel=1/(layer.getScreenCTM()?.a?Math.hypot(layer.getScreenCTM().a,layer.getScreenCTM().b):1);
            if(sector.shape==='polygon' && polygonMode==='vertices' && sector.points?.length) {
                const isValid=SectorGeometry.simplePolygon(sector.points);
                const scaledPoints=sector.points.map(([u,v])=>[u*width,v*height]);
                const outline=svgNode('polygon',{
                    points:scaledPoints.map(pt=>pt.join(',')).join(' '),
                    'class':`sector-selection sector-polygon-outline${isValid?'':' is-invalid'}`,
                    'data-sector-handle':'move',
                });
                group.append(outline);
                const handleRadius=9.5*pixel;
                for(const [index,[vx,vy]] of scaledPoints.entries()) {
                    const activeVertex=gesture?.handle==='vertex'&&gesture.vertexIndex===index;
                    group.append(svgNode('circle',{
                        cx:vx,cy:vy,r:handleRadius,
                        'class':`sector-handle sector-vertex-handle${activeVertex?' is-active':''}`,
                        'data-sector-vertex':String(index),
                        'aria-label':`Punto ${index+1}`,
                    }));
                }
            } else {
                const rect=svgNode('rect',{x:-width/2,y:-height/2,width,height,'class':'sector-selection','data-sector-handle':'move'});
                group.append(rect);
                const handleSize=9*pixel;
                for(const [id,x,y] of [['nw',-width/2,-height/2],['n',0,-height/2],['ne',width/2,-height/2],['e',width/2,0],
                    ['se',width/2,height/2],['s',0,height/2],['sw',-width/2,height/2],['w',-width/2,0]]) {
                    group.append(svgNode('rect',{x:x-handleSize,y:y-handleSize,width:handleSize*2,height:handleSize*2,'class':'sector-handle','data-sector-handle':id}));
                }
                const rotateY=-height/2-32*pixel;
                group.append(svgNode('line',{x1:0,y1:-height/2,x2:0,y2:rotateY,class:'sector-rotation-guide','vector-effect':'non-scaling-stroke'}));
                group.append(svgNode('circle',{cx:0,cy:rotateY,r:handleSize,'class':'sector-handle sector-rotation','data-sector-handle':'rotate'}));
            }
        }
        layer.append(group);
    }
    function decorateLegendGroup(entry,active) {
        const {sector,group}=entry;
        if(!group) return;
        group.classList.toggle('is-legend-selected',active);
        for(const node of group.querySelectorAll('.sector-legend-frame, .sector-label')) node.remove();
        if(!active) return;
        const width=Math.max(1,Number(sector.width)||1);
        const height=Math.max(1,Number(sector.height)||1);
        const pad=4;
        const frame=svgNode('rect',{x:-width/2-pad,y:-height/2-pad,width:width+pad*2,height:height+pad*2,rx:4,class:'sector-legend-frame'});
        const label=svgNode('text',{x:0,y:0,class:'sector-label','text-anchor':'middle','dominant-baseline':'central'});
        label.textContent=sector.name;
        group.append(frame,label);
    }
    function combinedSectorBounds(sectors,dims) {
        let minX=Infinity,minY=Infinity,maxX=-Infinity,maxY=-Infinity;
        for(const s of sectors) {
            const rad=(Number(s.rotation)||0)*Math.PI/180;
            const cos=Math.abs(Math.cos(rad)),sin=Math.abs(Math.sin(rad));
            const w=Math.max(1,Number(s.width)||1),h=Math.max(1,Number(s.height)||1);
            const hw=(w*cos+h*sin)/2,hh=(w*sin+h*cos)/2;
            minX=Math.min(minX,s.x-hw);maxX=Math.max(maxX,s.x+hw);
            minY=Math.min(minY,s.y-hh);maxY=Math.max(maxY,s.y+hh);
        }
        if(!Number.isFinite(minX)||!dims?.width||!dims?.height) return null;
        return {minX:minX/dims.width,maxX:maxX/dims.width,minY:minY/dims.height,maxY:maxY/dims.height};
    }
    function syncLegendVisualState() {
        for(const [key,button] of legendButtonsByKey) {
            const active=key===selectedLegendKey;
            button.classList.toggle('is-selected',active);
            button.setAttribute('aria-selected',String(active));
        }
    }
    function setSelectedLegendKey(nextKey,{focus=false}={}) {
        const resolved=nextKey && legendSectorsByKey.has(nextKey) ? nextKey : null;
        const prevKey=selectedLegendKey;
        if(prevKey && prevKey!==resolved) {
            for(const entry of sectorGroupsByKey.get(prevKey)||[]) decorateLegendGroup(entry,false);
            const prevButton=legendButtonsByKey.get(prevKey);
            if(prevButton) {prevButton.classList.remove('is-selected');prevButton.setAttribute('aria-selected','false');}
        }
        selectedLegendKey=resolved;
        if(resolved) {
            if(prevKey!==resolved) {
                for(const entry of sectorGroupsByKey.get(resolved)||[]) decorateLegendGroup(entry,true);
                const nextButton=legendButtonsByKey.get(resolved);
                if(nextButton) {nextButton.classList.add('is-selected');nextButton.setAttribute('aria-selected','true');}
            }
            if(focus && current?.viewer?.focusNormalizedBox) {
                const dims=dimensions();
                const bounds=combinedSectorBounds(legendSectorsByKey.get(resolved)||[],dims);
                if(bounds) current.viewer.focusNormalizedBox(bounds);
            }
        }
        if(prevKey===resolved) syncLegendVisualState();
    }
    legendList.addEventListener('click',event=>{
        const button=event.target.closest('.sector-legend-item');
        if(!button || editing) return;
        const key=button.dataset.legendKey || '';
        if(!key) return;
        setSelectedLegendKey(selectedLegendKey===key ? null : key,{focus:selectedLegendKey!==key});
    });
    function tracedPolygon() {
        const points=editing.vertices;
        if(points.length!==8) return null;
        const xs=points.map(p=>p[0]),ys=points.map(p=>p[1]);
        const left=Math.min(...xs),right=Math.max(...xs),top=Math.min(...ys),bottom=Math.max(...ys);
        const x=(left+right)/2,y=(top+bottom)/2,width=Math.max(1,right-left),height=Math.max(1,bottom-top);
        const normalized=points.map(p=>[Math.max(-.5,Math.min(.5,(p[0]-x)/width)),
            Math.max(-.5,Math.min(.5,(p[1]-y)/height))]);
        return SectorGeometry.simplePolygon(normalized)
            ? {...editing.draft,x,y,width,height,rotation:0,points:normalized} : null;
    }
    function drawVertices() {
        const points=editing.vertices,color=editing.draft.color,polygon=tracedPolygon();
        if(polygon) drawSector(polygon);
        if(points.length>1) {
            layer.append(svgNode(points.length===8?'polygon':'polyline',
                {points:points.join(' '),fill:'none',stroke:color,'stroke-width':2,'vector-effect':'non-scaling-stroke'}));
        }
        const matrix=layer.getScreenCTM();
        const radius=5/(matrix?Math.hypot(matrix.a,matrix.b)||1:1);
        for(const [cx,cy] of points) {
            layer.append(svgNode('circle',{cx,cy,r:radius,fill:color,stroke:'white','stroke-width':1.5,'vector-effect':'non-scaling-stroke'}));
        }
    }
    function updateEditButtons() {
        const available=editable() && Boolean(current.plan.sectors?.length);
        const pressed=selecting||Boolean(editing);
        for(const [id,kind] of [['btnPdfEditSectors','pdf'],['btnCadEditSectors','dxf'],['fullscreenEditSectors',null]]) {
            const button=byId(id);
            button.hidden=!available||(kind!==null&&current?.kind!==kind);
            button.disabled=Boolean(editing||saving||current?.isBusy?.());
            button.setAttribute('aria-pressed',String(pressed));
            button.classList.toggle('active',pressed);
            button.title=selecting?'Volver a explorar el plano':'Seleccionar un sector para moverlo o ajustarlo';
        }
    }
    function leaveSelection() {
        if(!selecting) return;
        selecting=false;
        draw();
    }
    async function toggleSelection() {
        if(selecting) {leaveSelection();return;}
        if(!editable()||!current.plan.sectors?.length||editing||saving||current.isBusy?.()) return;
        const context=current;
        if(!(await window.workbookEditor.requestClose())||!valid(context)||!editable()) return;
        await context.setMode('explore');
        if(!valid(context)||!editable()) return;
        setSelectedLegendKey(null);
        selecting=true;
        draw();
    }
    function buildSvgSignature(sectors,dims) {
        const parts=[current?.kind||'pdf',dims.page,dims.width.toFixed(2),dims.height.toFixed(2),dims.unit.toFixed(4),selectable()?'1':'0',editing?`e:${editing.draft.id}`:''];
        for(const s of sectors) {
            parts.push(`${s.id}|${s.x}|${s.y}|${s.width}|${s.height}|${s.rotation}|${s.shape}|${s.color}|${s.name}|${s.strokes?.length||0}|${s.points?.length||0}`);
        }
        return parts.join(';');
    }
    function draw(force=false) {
        updateEditButtons();
        if(!current) {legend.hidden=true;return;}
        const dims=dimensions();
        if(!dims) {legend.hidden=true;return;}
        const sectors=(current.plan.sectors||[]).filter(sector=>sector.page===dims.page && sector.id!==editing?.draft.id);
        const host=current.kind==='pdf'?current.viewer.stage:current.viewer.svg;
        const svgSig=editing?'':buildSvgSignature(sectors,dims);
        const needSvg=force || Boolean(editing) || !host || layer?.parentNode!==host || svgSig!==drawnSignature;
        if(needSvg) {
            if(!ensureLayer()) {legend.hidden=true;return;}
            layer.replaceChildren();
            sectorGroupsByKey.clear();
            for(const sector of sectors) drawSector(sector);
            if(editing && editing.draft.page===dims.page) {
                if(editing.vertices) drawVertices();
                else {drawSector(editing.draft,!paint);sectors.push(editing.draft);}
            }
            drawnSignature=editing?'':svgSig;
            if(selectedLegendKey && !editing) {
                for(const entry of sectorGroupsByKey.get(selectedLegendKey)||[]) decorateLegendGroup(entry,true);
            }
        } else if(layer) {
            layer.classList.toggle('editing',Boolean(editing));
        }

        const legendEntries=new Map();
        const legendParts=[];
        for(const sector of sectors) {
            const key=legendKeyOf(sector);
            let groupList=legendEntries.get(key);
            if(!groupList) {
                groupList=[];
                legendEntries.set(key,groupList);
                legendParts.push(`${sector.name}\0${String(sector.color||'').toLowerCase()}`);
            }
            groupList.push(sector);
        }
        const nextLegendSig=legendParts.join('\n');
        const frame=current.viewport.closest('.plan-view-frame');
        if(frame && legend.parentNode!==frame) frame.append(legend);
        if(force || nextLegendSig!==legendSignature) {
            legendSectorsByKey.clear();
            legendButtonsByKey.clear();
            legendList.replaceChildren();
            const fragment=document.createDocumentFragment();
            for(const [key,listItems] of legendEntries) {
                const sample=listItems[0];
                legendSectorsByKey.set(key,listItems);
                const row=document.createElement('li');row.className='sector-row';row.setAttribute('role','presentation');
                const button=document.createElement('button');button.type='button';
                button.className='sector-legend-item';
                button.setAttribute('role','option');
                button.dataset.legendKey=key;
                button.setAttribute('aria-selected',String(key===selectedLegendKey));
                if(key===selectedLegendKey) button.classList.add('is-selected');
                const swatch=document.createElement('span');swatch.className='sector-swatch';
                swatch.style.background=sample.color;swatch.setAttribute('aria-hidden','true');
                const name=document.createElement('span');name.className='sector-legend-name';name.textContent=sample.name;
                button.append(swatch,name);row.append(button);fragment.append(row);
                legendButtonsByKey.set(key,button);
            }
            legendList.append(fragment);
            legendSignature=nextLegendSig;
        } else {
            for(const [key,listItems] of legendEntries) legendSectorsByKey.set(key,listItems);
        }
        if(selectedLegendKey && (!legendSectorsByKey.has(selectedLegendKey) || editing)) {
            setSelectedLegendKey(null);
        } else {
            syncLegendVisualState();
        }
        legend.hidden=!frame||sectors.length===0;
    }
    function syncFields() {
        if(!editing) return;
        const s=editing.draft;
        const isExistingPolygon=s.shape==='polygon'&&!editing.vertices;
        byId('sectorEditColor').value=s.color;
        byId('sectorEditingName').textContent=s.name;
        byId('sectorBrushTools').hidden=s.shape!=='brush';
        byId('sectorPolygonTools').hidden=!isExistingPolygon;
        byId('sectorFigureTools').hidden=s.shape==='brush'||Boolean(editing.vertices)||(isExistingPolygon&&polygonMode==='vertices');
        byId('sectorEditShapeField').hidden=s.shape==='polygon';
        if(s.shape!=='brush'&&s.shape!=='polygon') byId('sectorEditShape').value=s.shape;
        byId('btnSectorUndoPoint').hidden=!editing.vertices?.length;
        byId('btnSectorPaint').setAttribute('aria-pressed',String(paint));
        byId('btnSectorTransform').setAttribute('aria-pressed',String(!paint));
        byId('btnSectorEditVertices').setAttribute('aria-pressed',String(polygonMode==='vertices'));
        byId('btnSectorPolygonTransform').setAttribute('aria-pressed',String(polygonMode==='transform'));
        const hint=byId('sectorDrawingHint');
        if(editing.vertices) {
            const count=editing.vertices.length;
            hint.textContent=count<8? `Marca ocho puntos en orden sobre el contorno del sector. ${count} de 8 puntos.`
                : tracedPolygon()?'8 de 8 puntos. Guarda el sector para confirmar el contorno.'
                :'El contorno se cruza o no encierra un área. Deshaz los puntos necesarios y vuelve a marcarlos.';
        } else if(isExistingPolygon) {
            if(!SectorGeometry.simplePolygon(s.points)) {
                hint.textContent='El contorno se cruza o no encierra un área. Ajusta los puntos sin cruzar los lados antes de guardar.';
            } else if(polygonMode==='vertices') {
                hint.textContent=`Arrastra cualquiera de los ${s.points.length} puntos para ajustar la forma sin mover los demás, o arrastra el interior para mover el sector.`;
            } else {
                hint.textContent='Arrastra la figura para moverla, sus bordes o esquinas para estirarla y el punto superior para girarla. Mayús mantiene las proporciones.';
            }
        } else {
            hint.textContent=paint?'Dibuja sobre el plano. Puedes añadir varios trazos; «Mover / ajustar» permite transformar el sector.':'Arrastra la figura para moverla, sus bordes o esquinas para estirarla y el punto superior para girarla. Mayús mantiene las proporciones.';
        }
    }
    function beginEditing(draft,previous,{transform=false,polygonTransform=false}={}) {
        selecting=false;
        setSelectedLegendKey(null);
        const vertices=draft.shape==='polygon'&&!draft.points?.length?[]:null;
        polygonMode=draft.shape==='polygon'&&draft.points?.length?(polygonTransform?'transform':'vertices'):'vertices';
        editing={context:current,previous,draft,vertices};paint=!transform&&draft.shape==='brush';
        byId('sectorKeepRatio').checked=false;
        dockCollapsed=false;syncDockCollapsed();
        current.viewport.classList.add('sector-editing');dock.hidden=false;syncFields();clampDockPosition();draw(true);
        window.projectWorkspace.update();
    }
    function stopEditing() {
        const pointer=gesture?.id;
        if(dockDrag) {
            if(dockHeader.hasPointerCapture(dockDrag.id)) dockHeader.releasePointerCapture(dockDrag.id);
            dockDrag=null;dock.classList.remove('is-dragging');
        }
        selecting=false;gesture=null;vertexTap=null;editing=null;paint=false;polygonMode='vertices';dockCollapsed=false;syncDockCollapsed();dock.hidden=true;
        if(pointer!==undefined&&current?.viewport.hasPointerCapture(pointer)) current.viewport.releasePointerCapture(pointer);
        if(current) current.viewport.classList.remove('sector-editing');
        for(const id of ['fullscreenCreateSector','btnPdfCreateSector','btnCadCreateSector','fullscreenSectors','btnPdfSectors','btnCadSectors']) {
            if(byId(id)) byId(id).disabled=Boolean(current?.isBusy?.());
        }
        draw();
    }
    async function hide(target) {
        if(!target.node.classList.contains('show')) return;
        await new Promise(resolve=>{target.node.addEventListener('hidden.bs.modal',resolve,{once:true});target.modal.hide();});
    }
    async function request(context,body) {
        const send=async()=>{
            const response=await fetch(context.plan.sectors_url,{credentials:'same-origin',cache:'no-store',
                ...(body?{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':csrfToken()},body:JSON.stringify(body)}:{})});
            const data=await response.json().catch(()=>({}));
            if(!response.ok) {
                const error=new Error(data.error||'No se pudieron guardar los sectores.');
                error.status=response.status;
                throw error;
            }
            return data;
        };
        const data=body&&window.relOffline?await window.relOffline.sectorRequest(context,body,send):await send();
        if(!valid(context)) return null;
        context.plan.sectors=data.sectors;
        if(typeof data.can_manage_plan_permissions==='boolean'&&context.plan.permissions) {
            context.plan.permissions.can_manage_plan_permissions=data.can_manage_plan_permissions;
            window.projectWorkspace?.update?.();
        }
        if(body?.action==='delete') {
            const buttons=context.kind==='pdf'?context.plan.markers:context.plan.motors;
            for(const button of buttons) if(button.sector_id===body.id) button.sector_id='';
        }
        draw();return data;
    }
    async function openList() {
        if(!current||editing||!(await window.workbookEditor.requestClose())) return;
        const context=current;memberSector=null;status(list,'');
        byId('planSectorRows').replaceChildren();byId('planSectorMembers').hidden=true;
        byId('planSectorRows').hidden=false;byId('btnSectorBack').hidden=true;
        byId('btnCreatePlanSector').hidden=!canAdd();list.modal.show();
        if (Array.isArray(context.plan.sectors)) {renderList();return;}
        status(list,'Cargando sectores…');
        try {if(await request(context)) {renderList();status(list,'');}}
        catch(error) {if(valid(context)) status(list,error.message);}
    }
    function renderList() {
        const rows=byId('planSectorRows');rows.replaceChildren();
        for(const sector of current.plan.sectors||[]) {
            const button=document.createElement('button');button.type='button';button.className='btn btn-outline-secondary text-start sector-row';
            const swatch=document.createElement('span');swatch.className='sector-swatch';swatch.style.background=sector.color;
            const name=document.createElement('span');name.textContent=sector.name+(current.kind==='pdf'?` · Página ${sector.page}`:'');
            button.append(swatch,name);button.onclick=()=>showMembers(sector);rows.append(button);
        }
        if(!rows.childElementCount) rows.textContent='Este plano no tiene sectores. Puedes crearlos cuando los necesites.';
    }
    function planPoint(position) {
        if(current.kind==='pdf') {
            const {width,height}=current.plan.pages[position.page-1];
            const unit=Math.max(width,height)/1000;
            return {page:position.page,x:position.x*width/unit,y:position.y*height/unit};
        }
        const d=dimensions();
        return {page:1,x:(position.svg_x-current.viewer.initial.x)/d.unit,y:(position.svg_y-current.viewer.initial.y)/d.unit};
    }
    function sectorForButton(button) {
        return button.sector_id ?? SectorGeometry.sectorAt(current.plan.sectors||[],planPoint(button))?.id ?? '';
    }
    function placementError(sectorId, position) {
        const allowed = current?.plan.permissions?.allowed_sector_id;
        if (allowed && sectorId !== allowed) {
            const sector = current.plan.sectors?.find(item => item.id === allowed);
            return sector ? `Coloca el botón dentro del sector «${sector.name}».` : 'El sector asignado ya no está disponible.';
        }
        if(!sectorId) return '';
        const sector=current?.plan.sectors?.find(item=>item.id===sectorId);
        const d=dimensions();
        if(!sector||!d) return 'El sector seleccionado ya no está disponible.';
        if(current.kind==='pdf'&&sector.page!==position.page) {
            return `Coloca el botón en el sector «${sector.name}» de la página ${sector.page}.`;
        }
        return SectorGeometry.containsPoint(sector,planPoint(position))?'':`Coloca el botón dentro del sector «${sector.name}».`;
    }
    function showMembers(sector) {
        // Selecting a button or action opens its page in the viewer.
        const context=current;
        if(!valid(context)) return;
        memberSector=sector;
        const onSectorPage = action => async () => {
            try {
                if (context.kind === 'pdf' && context.viewer.pageNumber !== sector.page) {
                    await context.viewer.setPage(sector.page);
                }
                if (valid(context) && memberSector === sector && list.node.classList.contains('show')) await action();
            } catch (error) { if (valid(context)) status(list,error.message); }
        };
        byId('planSectorRows').hidden=true;byId('btnSectorBack').hidden=false;
        const body=byId('planSectorMembers');body.hidden=false;body.replaceChildren();
        const title=document.createElement('h3');title.className='h6 text-break';title.textContent=sector.name;body.append(title);
        if(editable()) {
            const actions=document.createElement('div');actions.className='d-flex gap-2 mb-3';
            const edit=document.createElement('button');edit.type='button';edit.className='btn btn-outline-primary btn-sm';edit.textContent='Editar sector';edit.onclick=onSectorPage(()=>configure(sector));
            const copy=document.createElement('button');copy.type='button';copy.id='btnCopyPlanSector';copy.className='btn btn-outline-primary btn-sm';copy.textContent='Copiar sector';copy.onclick=onSectorPage(()=>copySector(sector));
            const remove=document.createElement('button');remove.type='button';remove.className='btn btn-outline-danger btn-sm';remove.textContent='Eliminar sector';
            remove.onclick=async()=>{
                if(saving || !confirm(`¿Eliminar el sector «${sector.name}»? Sus botones se conservarán.`)) return;
                saving=true;remove.disabled=true;
                try {
                    const tracker=window.projectWorkspace?.trackAutoSaveUpload;
                    const run=()=>request(context,{action:'delete',id:sector.id,previous:sector});
                    const sectorAnchor=()=>remove.isConnected&&remove.getBoundingClientRect().width>0?remove:(window.projectWorkspace?.full?byId('fullscreenSectors'):byId(context.kind==='pdf'?'btnPdfSectors':'btnCadSectors'));
                    if(await (tracker ? tracker(context.plan,{label:'Actualizando sectores en la nube…',doneLabel:'Sectores actualizados en la nube',anchor:sectorAnchor},run) : run())) {
                        window.projectWorkspace.dirty();byId('btnSectorBack').click();
                    }
                } catch(error){status(list,error.message);}
                finally{saving=false;remove.disabled=false;draw();}
            };
            actions.classList.add('flex-wrap');actions.append(edit,copy,remove);body.append(actions);
        }
        const rows=document.createElement('div');rows.className='sector-list';body.append(rows);
        const buttons=context.kind==='pdf'?context.plan.markers:context.plan.motors;
        let count=0;
        for(const [index,button] of buttons.entries()) {
            if(sectorForButton(button)!==sector.id) continue;
            count++;
            const row=document.createElement('button');row.type='button';row.className='btn btn-outline-secondary text-start';
            row.textContent=[button.label||button.name||`Botón ${index+1}`,button.category_name,button.sheet_name||button.source_sheet||'Sin hoja'].filter(Boolean).join(' · ');
            row.onclick=onSectorPage(async()=>{await hide(list);if(!valid(context))return;
                if(context.kind==='pdf') window.pdfWorkflow.select(button.id,false);
                else window.planWorkflow.select(button.id,true);
            });rows.append(row);
        }
        const total=document.createElement('p');total.className='small text-muted';total.textContent=`${count} ${count===1?'botón pertenece':'botones pertenecen'} a este sector.`;title.after(total);
        if(!count) rows.textContent='Este sector no tiene botones.';
    }
    async function copySector(sector) {
        if(!editable()||editing||saving||current?.isBusy?.()||!(await window.workbookEditor.requestClose())) return;
        const context=current;
        await hide(list);if(!valid(context)||!editable()) return;
        await context.setMode('explore');if(!valid(context)||!editable()) return;
        const dims=dimensions();if(!dims) return;
        const draft=clone(sector);
        delete draft.created_by;
        draft.id=newId();draft.page=dims.page;
        draft.x=Math.max(0,Math.min(dims.width,sector.x+30));
        draft.y=Math.max(0,Math.min(dims.height,sector.y+30));
        beginEditing(draft,null,{transform:true,polygonTransform:true});
        byId('sectorDrawingHint').textContent='Copia del sector: arrástrala hasta su nueva ubicación. Conserva el nombre, color y leyenda del original. Guardar sector confirma la copia; Cancelar la descarta.';
        byId('btnSectorSave').focus();
    }
    async function configure(sector=null) {
        if(!(sector?editable():canAdd())||editing||!(await window.workbookEditor.requestClose())) return;
        const context=current;
        await hide(list);if(!valid(context)) return;
        configTarget={context,previous:sector?clone(sector):null};
        byId('planSectorSettingsTitle').textContent=sector?'Editar sector':'Crear sector';
        byId('sectorName').value=sector?.name||'';byId('sectorShape').value=sector?.shape||'brush';
        byId('sectorColor').value=sector?.color||'#22c55e';status(settings,'');settings.modal.show();
    }
    byId('btnStartSectorDrawing').onclick=async()=>{
        const target=configTarget;
        if(!target||!valid(target.context)||!(target.previous?editable():canAdd())) return;
        const name=byId('sectorName').value.trim();if(!name) {status(settings,'Escribe un nombre para el sector.');return;}
        const shape=byId('sectorShape').value,color=byId('sectorColor').value;
        await hide(settings);if(!valid(target.context)||!(target.previous?editable():canAdd())) return;
        await current.setMode('explore');
        if(!valid(target.context)||!(target.previous?editable():canAdd())) return;
        const d=dimensions();if(!d) return;
        const previous=target.previous;
        let draft=previous?clone(previous):{id:newId(),page:d.page,x:d.width/2,y:d.height/2,width:Math.min(d.width,d.height)*.35,height:Math.min(d.width,d.height)*.35,rotation:0};
        if(!previous) {
            // Start shapes in the visible portion of a zoomed or panned plan.
            ensureLayer();const rect=current.viewport.getBoundingClientRect();
            const center=point({clientX:rect.left+rect.width/2,clientY:rect.top+rect.height/2});
            if(center) {draft.x=Math.max(0,Math.min(d.width,center.x));draft.y=Math.max(0,Math.min(d.height,center.y));}
        }
        if(shape==='brush' && previous?.shape!=='brush') {draft.strokes=[];draft.brush_size=.1;}
        if(shape!=='polygon') delete draft.points;
        if((!previous||shape!==previous.shape)&&(shape==='circle'||shape==='square')) draft.height=draft.width;
        if(shape==='rectangle' && !previous) draft.height=draft.width*.6;
        Object.assign(draft,{shape,name,color});
        beginEditing(draft,previous);
    };
    byId('btnCreatePlanSector').onclick=()=>configure();
    byId('btnSectorBack').onclick=()=>{memberSector=null;byId('planSectorMembers').hidden=true;byId('planSectorRows').hidden=false;byId('btnSectorBack').hidden=true;renderList();status(list,'');};
    byId('btnSectorCancel').onclick=()=>{if(!saving)stopEditing();};
    async function saveSector(finish = true) {
        const draft=editing;if(!draft||saving||gesture) return;
        if(!(draft.previous?editable():canAdd())||!valid(draft.context)) return;
        if(draft.draft.shape==='brush'&&!draft.draft.strokes?.length) {byId('sectorDrawingHint').textContent='Dibuja al menos un trazo antes de guardar.';return;}
        const sector=draft.vertices?tracedPolygon():draft.draft;
        if(!sector) {syncFields();return;}
        if(sector.shape==='polygon'&&!SectorGeometry.simplePolygon(sector.points)) {
            byId('sectorDrawingHint').textContent='El contorno se cruza o no encierra un área. Ajusta los puntos antes de guardar.';
            return;
        }
        saving=true;dock.querySelectorAll('button,input,select').forEach(node=>{node.disabled=true;});
        try {
            const tracker=finish ? window.projectWorkspace?.trackAutoSaveUpload : null;
            const run=()=>request(draft.context,{action:'save',sector,previous:draft.previous});
            const sectorAnchor=()=>{const saveBtn=byId('btnSectorSave');if(saveBtn&&!dock.hidden&&saveBtn.getBoundingClientRect().width>0)return saveBtn;return window.projectWorkspace?.full?byId('fullscreenSectors'):byId(draft.context.kind==='pdf'?'btnPdfSectors':'btnCadSectors');};
            if(await (tracker ? tracker(draft.context.plan,{label:'Subiendo sector a la nube…',doneLabel:'Sector subido a la nube',anchor:sectorAnchor},run) : run())) {
                window.projectWorkspace.dirty();
                if (finish) stopEditing();
                else if (editing === draft) draft.previous = clone(sector);
            }
        }catch(error){byId('sectorDrawingHint').textContent=error.message;}
        finally{saving=false;dock.querySelectorAll('button,input,select').forEach(node=>{node.disabled=false;});draw();}
    };
    byId('btnSectorSave').onclick=()=>saveSector(true);
    byId('btnSectorPaint').onclick=()=>{paint=true;syncFields();draw();};
    byId('btnSectorTransform').onclick=()=>{paint=false;syncFields();draw();};
    byId('btnSectorEditVertices').onclick=()=>{if(!editing||saving)return;polygonMode='vertices';syncFields();draw(true);};
    byId('btnSectorPolygonTransform').onclick=()=>{if(!editing||saving)return;polygonMode='transform';syncFields();draw(true);};
    byId('btnSectorUndo').onclick=()=>{editing?.draft.strokes?.pop();draw();};
    byId('btnSectorUndoPoint').onclick=()=>{editing?.vertices?.pop();syncFields();draw();};
    byId('sectorEditShape').onchange=()=>{
        if(!editing||saving||editing.draft.shape==='brush') return;
        editing.draft.shape=byId('sectorEditShape').value;
        if(['circle','square'].includes(editing.draft.shape)) editing.draft.height=editing.draft.width;
        syncFields();draw();
    };
    byId('sectorEditColor').oninput = event => {
        if(!editing||saving) return;
        editing.draft.color = event.target.value;
        draw();
    };
    function pointerDown(event) {
        if(!canAdd()||saving||!valid(current)||event.button!==0||!layer||event.currentTarget!==current.viewport) return;
        if(editing?.vertices) {
            vertexTap=event.isPrimary?{id:event.pointerId,x:event.clientX,y:event.clientY}:null;
            return;
        }
        if(gesture) {event.preventDefault();event.stopImmediatePropagation();return;}
        const vertexEl=event.target.closest('[data-sector-vertex]');
        if(vertexEl&&editing&&editing.draft.shape==='polygon'&&!editing.vertices&&polygonMode==='vertices') {
            const vertexIndex=Number(vertexEl.dataset.sectorVertex);
            if(Number.isInteger(vertexIndex)&&vertexIndex>=0&&vertexIndex<editing.draft.points.length) {
                const p=point(event);if(!p) return;
                event.preventDefault();event.stopImmediatePropagation();
                current.viewport.setPointerCapture(event.pointerId);
                const worldPoints=editing.draft.points.map(pt=>SectorGeometry.transform(editing.draft,pt));
                gesture={id:event.pointerId,start:p,before:clone(editing.draft),handle:'vertex',vertexIndex,worldPoints};
                draw(true);
                return;
            }
        }
        let handle=event.target.closest('[data-sector-handle]')?.dataset.sectorHandle;
        if(!editing) {
            const id=event.target.closest('.sector-selectable')?.dataset.sectorId;
            const sector=current.plan.sectors?.find(row=>row.id===id);
            if(!sector||!selectable()) return;
            beginEditing(clone(sector),clone(sector),{transform:true});handle='move';
        }
        const p=point(event),d=dimensions();if(!p) return;
        if(!paint&&!handle) return;
        if(paint&&(p.x<0||p.y<0||p.x>d.width||p.y>d.height)) return;
        event.preventDefault();event.stopImmediatePropagation();
        if(gesture) return;
        current.viewport.setPointerCapture(event.pointerId);
        const s=editing.draft;
        gesture={id:event.pointerId,start:p,before:clone(s),handle:paint?'paint':handle};
        if(paint) {gesture.points=[[p.x,p.y]];gesture.previous=clone(s.strokes||[]);paintStroke();}
    }
    function paintStroke() {
        const s=editing.draft,g=gesture;
        const previous=g.previous.map(stroke=>stroke.map(p=>SectorGeometry.transform(g.before,p)));
        const strokes=[...previous,g.points],pts=strokes.flat(),r=Number(byId('sectorBrushWidth').value)/2;
        const xs=pts.map(p=>p[0]),ys=pts.map(p=>p[1]);
        const left=Math.min(...xs)-r,right=Math.max(...xs)+r,top=Math.min(...ys)-r,bottom=Math.max(...ys)+r;
        s.x=(left+right)/2;s.y=(top+bottom)/2;s.width=s.height=Math.max(right-left,bottom-top);s.rotation=0;
        s.brush_size=r*2/s.width;
        s.strokes=strokes.map(stroke=>stroke.map(p=>[(p[0]-s.x)/s.width,(p[1]-s.y)/s.height]));
        draw();syncFields();
    }
    function pointerMove(event) {
        if(vertexTap?.id===event.pointerId && Math.hypot(event.clientX-vertexTap.x,event.clientY-vertexTap.y)>(event.pointerType==='touch'?14:6)) vertexTap=null;
        if(!gesture||event.pointerId!==gesture.id) return;
        event.preventDefault();event.stopImmediatePropagation();
        const p=point(event);if(!p) return;
        const g=gesture,s=editing.draft,b=g.before,d=dimensions();
        if(g.handle==='paint') {
            const last=g.points[g.points.length-1];
            if(Math.hypot(p.x-last[0],p.y-last[1])<1) return;
            if(g.points.length>=5000) return;
            g.points.push([Math.max(0,Math.min(d.width,p.x)),Math.max(0,Math.min(d.height,p.y))]);paintStroke();return;
        }
        if(g.handle==='vertex') {
            const wx=Math.max(0,Math.min(d.width,p.x)),wy=Math.max(0,Math.min(d.height,p.y));
            const nextWorld=g.worldPoints.map((pt,idx)=>idx===g.vertexIndex?[wx,wy]:[pt[0],pt[1]]);
            Object.assign(s,SectorGeometry.fromWorldPolygon(g.before,nextWorld));
            draw(true);syncFields();return;
        }
        if(g.handle==='move') {s.x=Math.max(0,Math.min(d.width,b.x+p.x-g.start.x));s.y=Math.max(0,Math.min(d.height,b.y+p.y-g.start.y));}
        else if(g.handle==='rotate') {
            const a=Math.atan2(g.start.y-b.y,g.start.x-b.x),angle=Math.atan2(p.y-b.y,p.x-b.x);
            s.rotation=((b.rotation+(angle-a)*180/Math.PI+540)%360)-180;
        } else {
            Object.assign(s,SectorGeometry.resize(b,g.handle,p,byId('sectorKeepRatio').checked||event.shiftKey));
            s.x=Math.max(0,Math.min(d.width,s.x));s.y=Math.max(0,Math.min(d.height,s.y));
        }
        draw();syncFields();
    }
    function pointerUp(event) {
        if(vertexTap?.id===event.pointerId) {
            vertexTap=null;
            const points=editing?.vertices;
            if(event.type!=='pointerup'||!points||points.length===8||saving) return;
            const p=point(event),d=dimensions();
            if(!p||!d||p.x<0||p.x>d.width||p.y<0||p.y>d.height) return;
            points.push([p.x,p.y]);syncFields();draw();
            return;
        }
        if(!gesture||event.pointerId!==gesture.id) return;
        event.preventDefault();event.stopImmediatePropagation();
        if(event.type==='pointercancel') editing.draft=gesture.before;
        gesture=null;
        if(current.viewport.hasPointerCapture(event.pointerId))current.viewport.releasePointerCapture(event.pointerId);
        draw();syncFields();
    }
    const bound=new WeakSet();
    function render(context) {
        if(!context) {stopEditing();setSelectedLegendKey(null);removeLayer();legend.remove();legend.hidden=true;drawnSignature='';legendSignature='';legendSectorsByKey.clear();legendButtonsByKey.clear();sectorGroupsByKey.clear();current=null;updateEditButtons();list.modal.hide();settings.modal.hide();return;}
        if(current?.plan!==context.plan) {stopEditing();setSelectedLegendKey(null);legendCollapsed=false;syncLegendCollapsed();removeLayer();drawnSignature='';legendSignature='';list.modal.hide();settings.modal.hide();}
        current=context;
        if((editing&&!(editing.previous?editable():canAdd()))||(!editable()&&selecting)) stopEditing();
        if(selecting&&!current.plan.sectors?.length) leaveSelection();
        for(const prefix of ['Pdf','Cad']) {
            const relevant=context.kind===(prefix==='Pdf'?'pdf':'dxf');
            byId(`btn${prefix}CreateSector`).hidden=!relevant||!canAdd();
        }
        byId('fullscreenCreateSector').hidden=!canAdd();
        for(const id of ['fullscreenCreateSector','btnPdfCreateSector','btnCadCreateSector','fullscreenSectors','btnPdfSectors','btnCadSectors']) byId(id).disabled=Boolean(editing)||Boolean(context.isBusy?.());
        if(!bound.has(context.viewport)) {
            bound.add(context.viewport);
            context.viewport.addEventListener('pointerdown',pointerDown,true);
            context.viewport.addEventListener('pointermove',pointerMove,true);
            context.viewport.addEventListener('pointerup',pointerUp,true);
            context.viewport.addEventListener('pointercancel',pointerUp,true);
            context.viewport.addEventListener('contextmenu',event=>{
                if(event.target.closest('.sector-selectable,[data-sector-handle]')) event.preventDefault();
            });
            context.viewport.addEventListener('keydown',event=>{
                if(!['Enter',' '].includes(event.key)||editing||event.currentTarget!==current?.viewport) return;
                const id=event.target.closest('.sector-selectable')?.dataset.sectorId;
                const sector=current?.plan.sectors?.find(row=>row.id===id);
                if(!sector||!selectable()) return;
                event.preventDefault();event.stopImmediatePropagation();
                beginEditing(clone(sector),clone(sector),{transform:true});byId('btnSectorSave').focus();
            },true);
            context.viewport.addEventListener('plan-view-changed',()=>{if(current?.viewport===context.viewport)draw();});
        }
        if(editing && dimensions()?.page!==editing.draft.page) stopEditing();
        if(list.node.classList.contains('show')) {
            if(memberSector) {
                const refreshed=context.plan.sectors?.find(row=>row.id===memberSector.id);
                if(refreshed) showMembers(refreshed);
                else byId('btnSectorBack').click();
            } else {
                renderList();
            }
        }
        draw();
    }
    for(const prefix of ['Pdf','Cad']) {
        for(const [suffix,label,action] of [['Sectors','Sectores',openList],['EditSectors','Editar sectores',toggleSelection],['CreateSector','Crear sector',()=>configure()]]) {
            const button=document.createElement('button');button.id=`btn${prefix}${suffix}`;button.type='button';button.className='btn btn-outline-primary btn-sm';button.textContent=label;button.onclick=action;
            byId(prefix==='Pdf'?'pdfSectorActions':'cadSectorActions').append(button);
        }
    }
    for(const [id,label,action] of [['fullscreenSectors','Sectores',openList],['fullscreenCreateSector','Crear sector',()=>configure()]]) {
        const button=document.createElement('button');button.id=id;button.type='button';button.textContent=label;
        button.onclick=()=>{byId('btnPlanFullscreenMenu').click();action();};byId('fullscreenPlanMenu').append(button);
    }
    byId('fullscreenEditSectors').onclick=toggleSelection;
    document.addEventListener('pointerdown',event=>{
        if(!selectedLegendKey||editing||event.button!==0||!event.isPrimary) {legendOutsidePress=null;return;}
        const target=event.target;
        if(!(target instanceof Element)||legend.contains(target)) {legendOutsidePress=null;return;}
        legendOutsidePress={id:event.pointerId,x:event.clientX,y:event.clientY,plan:current?.plan,type:event.pointerType};
    },true);
    document.addEventListener('pointermove',event=>{
        if(!legendOutsidePress||legendOutsidePress.id!==event.pointerId) return;
        const limit=legendOutsidePress.type==='touch'?12:6;
        if(Math.hypot(event.clientX-legendOutsidePress.x,event.clientY-legendOutsidePress.y)>limit) legendOutsidePress=null;
    },true);
    document.addEventListener('pointerup',event=>{
        const press=legendOutsidePress;
        legendOutsidePress=null;
        if(!press||press.id!==event.pointerId||press.plan!==current?.plan||!selectedLegendKey) return;
        const limit=press.type==='touch'?12:6;
        if(Math.hypot(event.clientX-press.x,event.clientY-press.y)>limit) return;
        const target=document.elementFromPoint?.(event.clientX,event.clientY)||event.target;
        if(target instanceof Element && legend.contains(target)) return;
        setSelectedLegendKey(null);
    },true);
    document.addEventListener('pointercancel',()=>{legendOutsidePress=null;},true);
    document.addEventListener('wheel',()=>{legendOutsidePress=null;},{capture:true,passive:true});
    document.addEventListener('keydown',event=>{
        if(event.key!=='Escape'||saving) return;
        if(editing) {event.preventDefault();stopEditing();}
        else if(selecting) {event.preventDefault();leaveSelection();}
        else if(selectedLegendKey) {event.preventDefault();setSelectedLegendKey(null);}
    });
    window.planSectors={render,open:openList,create:()=>configure(),leaveSelection,placementError,sectorForButton,selectLegend:key=>setSelectedLegendKey(key,{focus:Boolean(key)}),clearLegendSelection:()=>setSelectedLegendKey(null),get selectedLegend(){return selectedLegendKey;},get selecting(){return selecting;},get editing(){return Boolean(editing);}};
    render(window.projectWorkspace?.active);
})();
