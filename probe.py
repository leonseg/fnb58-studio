import hid, time
devs=[d for d in hid.enumerate(0x2E3C,0x5558)]
for d in devs: print(d['interface_number'], d['usage_page'], d['usage'], d['path'], d['product_string'])
d=[x for x in devs if x['interface_number']==3][0]
h=hid.device(); h.open_path(d['path']); h.set_nonblocking(0)
def w(b): h.write(b'\x00'+b)
w(b"\xaa\x81"+b"\x00"*61+b"\x8e"); w(b"\xaa\x82"+b"\x00"*61+b"\x96"); w(b"\xaa\x82"+b"\x00"*61+b"\x96")
def crc8(data,poly=0x39,init=0x42):
    c=init
    for b in data:
        c^=b
        for _ in range(8): c=((c<<1)^poly)&0xff if c&0x80 else (c<<1)&0xff
    return c
t=time.time(); n=0; types={}
while time.time()-t<3:
    r=bytes(h.read(64,500))
    if not r: continue
    types[r[1]]=types.get(r[1],0)+1
    if r[1]==4 and n<3:
        n+=1
        o=2
        v=int.from_bytes(r[o:o+4],'little')/1e5; i=int.from_bytes(r[o+4:o+8],'little')/1e5
        dp=int.from_bytes(r[o+8:o+10],'little')/1e3; dn=int.from_bytes(r[o+10:o+12],'little')/1e3; tc=int.from_bytes(r[o+13:o+15],'little')/10
        print(len(r), r.hex(), 'V',v,'I',i,'D+',dp,'D-',dn,'T',tc,'b12',r[o+12],'crc ok', crc8(r[1:-1])==r[-1])
    if r[1]!=4 and types[r[1]]<3: print('type',r[1],r.hex())
    if time.time()-t>1 and types.get('_ref') is None: w(b"\xaa\x83"+b"\x00"*61+b"\x9e"); types['_ref']=1
print(types)
