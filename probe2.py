import hid, time, sys
d=[x for x in hid.enumerate(0x2E3C,0x5558) if x['interface_number']==3][0]
h=hid.device(); h.open_path(d['path'])
def w(b): print('w',b[:2].hex(), h.write(b'\x00'+b))
seq=sys.argv[1].split(',')
cmds={'81':b"\xaa\x81"+b"\x00"*61+b"\x8e",'82':b"\xaa\x82"+b"\x00"*61+b"\x96",'83':b"\xaa\x83"+b"\x00"*61+b"\x9e",'84':b"\xaa\x84"+b"\x00"*61+b"\xa6"}
for s in seq: w(cmds[s]); time.sleep(0.05)
t=time.time(); types={}; last=t
while time.time()-t<4:
    r=bytes(h.read(64,200))
    if r:
        types[r[1]]=types.get(r[1],0)+1
        if types[r[1]]<=2: print(round(time.time()-t,2),r.hex())
    if time.time()-last>0.5: w(cmds['83']); last=time.time()
print(types)
