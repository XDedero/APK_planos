"""Read actual authorized projects; only cache them on this device. No cloud writes."""
from pathlib import Path
import os,json
from playwright.sync_api import sync_playwright

ROOT=Path(__file__).resolve().parents[1]
os.environ['PLAYWRIGHT_BROWSERS_PATH']=str(ROOT/'.tools/playwright')
with sync_playwright() as p:
    browser=p.chromium.launch(headless=True)
    page=browser.new_page(viewport={'width':1365,'height':900})
    errors=[]
    page.on('pageerror',lambda error:errors.append(str(error)))
    page.goto('http://127.0.0.1:8766',wait_until='networkidle',timeout=60000)
    page.wait_for_function('window.appState?.user || window.pdfWorkflow',timeout=15000)
    projects=page.evaluate('''async()=>{
      const r=await fetch('/api/projects/cloud/');const d=await r.json();
      if(!r.ok)throw new Error(d.error);return d.plans;
    }''')
    assert projects,'The active company has no published projects to check'
    summaries=[]
    for project in projects:
        summary=page.evaluate('''async project=>{
          const response=await fetch(project.open_url,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
          const value=await response.json();if(!response.ok)throw new Error(value.error);
          const plan=value.plan;
          const metaResponse=await fetch(plan.workbook.metadata_url),meta=await metaResponse.json();
          if(!metaResponse.ok)throw new Error(meta.error);
          const names=new Set(meta.sheets.map(s=>s.name));
          if(plan.markers.some(b=>b.sheet_name&&!names.has(b.sheet_name)))throw new Error('Missing linked sheet');
          const pdf=await fetch(plan.source_url),bytes=new Uint8Array(await pdf.arrayBuffer());
          if(!pdf.ok||new TextDecoder().decode(bytes.slice(0,5))!=='%PDF-')throw new Error('Invalid PDF response');
          window.__openingTestPlan=plan;
          await window.pdfWorkflow.open(plan,{versionChecked:true});
          const shown=window.pdfWorkflow.currentPlan;
          if(!shown||shown.markers.length!==plan.markers.length||shown.sectors.length!==plan.sectors.length)
            throw new Error('Incomplete displayed project');
          for(const linked of plan.markers.filter(b=>b.workbook&&b.sheet_name)) {
            if(!await window.workbookEditor.open(linked.workbook))throw new Error('Excel viewer did not open');
            if(window.workbookEditor.sheet!==linked.sheet_name)throw new Error('Wrong linked Excel sheet');
            await window.workbookEditor.requestClose();
          }
          return {name:plan.name,buttons:plan.markers.length,sectors:plan.sectors.length,
                  sheets:meta.sheets.map(s=>s.name),warning:value.warning||''};
        }''',project)
        page.wait_for_function("document.querySelector('#pdfViewport canvas')?.width > 0",timeout=30000)
        summaries.append(summary)
    assert not errors,errors
    output=ROOT/'.private/screenshots';output.mkdir(exist_ok=True,parents=True)
    page.locator('#pdfViewport').screenshot(path=str(output/'project-opened-desktop.png'))
    page.set_viewport_size({'width':390,'height':844})
    page.locator('#pdfViewport').screenshot(path=str(output/'project-opened-mobile.png'))
    print(json.dumps({'checked':summaries,'javascript_errors':errors},ensure_ascii=False))
    print('PASS: actual projects open with linked sheets, valid PDF bytes, rendered canvas and Excel viewer.')
    browser.close()
