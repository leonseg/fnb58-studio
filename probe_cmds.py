import hid, time, sys
def crc8(data,poly=0x39,init=0x42):
    c=init
    for b in data:
        c^=b
        for _ in range(8): c=((c<<1)^poly)&0xff if c&0x80 else (c<<1)&0xff
    return c
def frame(cmd,payload=b""):
    inner=bytes([cmd])+payload+bytes(61-len(payload))
    return b"\xaa"+inner+bytes([crc8(inner)])
assert frame(0x81)[-1]==0x8e and frame(0x82)[-1]==0x96 and frame(0x83)[-1]==0x9e
d=[x for x in hid.enumerate(0x2E3C,0x5558) if x['interface_number']==3][0]
h=hid.device(); h.open_path(d['path'])
log=[]
def w(cmd,payload=b""):
    r=h.write(b"\x00"+frame(cmd,payload)); print(f"{time.time()-t0:6.2f} -> {cmd:02x} {payload.hex()} ret={r}")
def pump(sec):
    end=time.time()+sec; n4=0; last=time.time()
    global lastref
    while time.time()<end:
        r=bytes(h.read(64,50))
        if r:
            if r[1]==4:
                n4+=1
                if n4%25==1:
                    o=2; print(f"{time.time()-t0:6.2f}    V={int.from_bytes(r[o:o+4],'little')/1e5:.3f} I={int.from_bytes(r[o+4:o+8],'little')/1e5:.4f} D+={int.from_bytes(r[o+8:o+10],'little')/1e3:.3f} D-={int.from_bytes(r[o+10:o+12],'little')/1e3:.3f}")
            else: print(f"{time.time()-t0:6.2f} <- type {r[1]:02x} crc_ok={crc8(r[1:63])==r[63]} {r[:24].hex()}")
        if time.time()-lastref>1: w(0x83); lastref=time.time()
    print(f"   ({n4} data packets)")
t0=time.time(); lastref=t0
try:
    w(0x81); time.sleep(0.05); w(0x82); time.sleep(0.05); w(0x82)
    pump(1.5)
    if 'import' in sys.argv:
        w(0x84); pump(3)
    if 'trigger' in sys.argv:
        w(0x88, bytes([0]) + (5000).to_bytes(2,'little')); pump(4)
        w(0x89); pump(2)
finally:
    h.close()
