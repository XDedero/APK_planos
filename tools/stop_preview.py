"""Stop only the development server launched from this project."""
import subprocess,re
output=subprocess.check_output(['netstat','-ano','-p','tcp'],text=True,errors='replace')
matches=[]
for line in output.splitlines():
    fields=line.split()
    if len(fields)==5 and fields[1]=='127.0.0.1:8766' and fields[3]=='LISTENING':
        matches.append(int(fields[4]))
for pid in set(matches):
    result=subprocess.check_output(['wmic','process','where','ProcessId='+str(pid),'get','CommandLine','/value'],text=True,errors='replace')
    if 'tools\\preview.py' not in result and 'tools/preview.py' not in result:
        raise SystemExit('El puerto pertenece a otro programa; no se detuvo.')
    subprocess.run(['taskkill','/PID',str(pid),'/F'],check=True,capture_output=True)
    print('Vista previa propia detenida para actualizar el motor.')
