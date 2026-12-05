import hid, time
def crc8(data,poly=0x39,init=0x42):
    c=init
    for b in data:
        c^=b
        for _ in range(8): c=((c<<1)^poly)&0xff if c&0x80 else (c<<1)&0xff
    return c
d=[x for x in hid.enumerate(0x2E3C,0x5558) if x['interface_number']==3][0]
h=hid.device(); h.open_path(d['path'])
try:
    def w(b):
        r=h.write(b'\x00'+b); print('w',b[:2].hex(),r, '' if r>0 else h.error())
    for c in (b"\xaa\x81"+b"\x00"*61+b"\x8e", b"\xaa\x82"+b"\x00"*61+b"\x96", b"\xaa\x82"+b"\x00"*61+b"\x96"):
        w(c); time.sleep(0.05)
    t=time.time(); last=t; types={}; samples=0; bad=0; shown=0
    while time.time()-t<5:
        r=bytes(h.read(64,100))
        if r:
            types[r[1]]=types.get(r[1],0)+1
            if r[1]==4:
                if crc8(r[1:-1])!=r[-1]: bad+=1; continue
                samples+=4
                if shown<2:
                    shown+=1
                    for k in range(4):
                        o=2+15*k
                        print(k,'V',int.from_bytes(r[o:o+4],'little')/1e5,'I',int.from_bytes(r[o+4:o+8],'little')/1e5,
                          'D+',int.from_bytes(r[o+8:o+10],'little')/1e3,'D-',int.from_bytes(r[o+10:o+12],'little')/1e3,
                          'b12',r[o+12],'T',int.from_bytes(r[o+13:o+15],'little')/10)
            elif types[r[1]]<=2: print('type',r[1],r.hex())
        if time.time()-last>1: w(b"\xaa\x83"+b"\x00"*61+b"\x9e"); last=time.time()
    el=time.time()-t
    print(types,'samples/s',round(samples/el,1),'crc bad',bad)
finally:
    h.close()
