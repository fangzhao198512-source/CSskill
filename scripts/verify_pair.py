"""Local-only industrial A/B film QA. Requires ffprobe and ffmpeg. No network or ad actions."""
import argparse, csv, hashlib, json, re, subprocess as sp, itertools
from pathlib import Path
from fractions import Fraction
from concurrent.futures import ThreadPoolExecutor

def check(value, msg):
    if not value:
        raise ValueError(msg)
def digest(p):
    with p.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()
def cmd(*args):
    result = sp.run(args, stdin=sp.DEVNULL, capture_output=True, timeout=300)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors='replace')[-1200:])
    return result
def review(p, usage, dest, tag):
    check(p.is_file(), 'Missing video file')
    src=['-protocol_whitelist','file','-i',str(p.resolve())]
    run=['ffmpeg','-nostdin','-hide_banner','-xerror','-threads','3','-filter_threads','2',*src]
    st=json.loads(cmd('ffprobe','-v','error',*src,'-show_streams','-of','json').stdout)['streams']
    check(len(st)==2,'Expected one video and one audio stream')
    v, a = [next(s for s in st if s['codec_type']==t) for t in ['video','audio']]
    fps=Fraction(v['r_frame_rate'])
    check((v['codec_name'],v['width'],v['height'],fps,v['pix_fmt'])==('h264',1080,1920,30,'yuv420p'),'Expected 1080x1920 H264 30p')
    check(a['codec_name']=='aac' and abs(float(v['duration'])-float(a['duration']))<.05,'AAC or duration mismatch')
    check(abs(float(a['start_time'])-float(v['start_time']))<.034,'Audio time offset')
    sourcehash= digest(p)
    audio=cmd(*run,'-v','error','-map','0:a','-c:a','copy','-f','hash','-hash','sha256','-').stdout.decode().strip()
    result=cmd(*run,'-vf','blackdetect=d=0.10:pix_th=0.06,freezedetect=d=0.5:n=-60dB','-an','-fps_mode','passthrough','-f','framemd5','-')
    log=result.stderr.decode(errors='replace')
    check('black_start:' not in log and 'freeze_start:' not in log,'Review black or frozen frames in '+tag)
    frames=[line.split(',') for line in result.stdout.decode().splitlines() if line and not line.startswith('#')]
    count=len(frames)
    check(count==int(v['nb_frames']) and all(int(r[2])==i for i,r in enumerate(frames)),'Missing frames or timestamp gap')
    meter=cmd(*run,'-vn','-af','ebur128=peak=true','-f','null','-').stderr.decode(errors='replace').split('Summary:')[-1]
    loud=float(re.search(r'I:\s*([-\d.]+) LUFS',meter)[1])
    peak=float(re.search(r'Peak:\s*([-\d.]+) dBFS',meter)[1])
    check(-21<=loud<=-13 and peak<=-0.8,'Listen and correct loudness')
    with usage.open(encoding='utf-8-sig',newline='') as f:
        rows=list(csv.DictReader(f))
    points=[]; bounds=[]; keys=[]; n=0
    for row in rows:
        start,end=int(row['start_frame']),int(row['end_frame_exclusive'])
        check(start==n and end-start==int(row['frames']) and end-start>=3,'Shot log gap/invalid length')
        n=end
        points += [start,(start+end)//2,end-1]
        bounds.append([start,end-1])
        keys.append((row['hash'],row['start'],row['end'],int(row['frames'])))
    check(n==count and 2<=len(rows)<=48, 'Shot count/length mismatch')
    select="select='" + '+'.join('eq(n,%d)'%x for x in points) + "'"
    cmd(*run,'-v','error','-n','-vf',select+',scale=180:320,tile=3x'+str(len(rows)),'-frames:v','1','-q:v','2',str(dest/(tag+'-cuts.jpg')))
    raw=cmd(*run,'-v','error','-vf',select+',scale=9:8:flags=area,format=gray','-fps_mode','passthrough','-f','rawvideo','-').stdout
    check(len(raw)==72*len(points),'Frame sampling failed')
    hashes=[]
    for i in range(0,len(raw),72):
        px=raw[i:i+72]
        hashes.append(sum((px[r*9+c]>px[r*9+c+1])<<(r*8+c) for r in range(8) for c in range(8)))
    groups=[hashes[j:j+3] for j in range(0,len(hashes),3)]
    similar=[]
    for x,y in itertools.combinations(range(len(groups)),2):
        ds=[(m^n).bit_count() for m,n in zip(groups[x],groups[y])]
        if sorted(ds)[1]<=6:
            similar.append([x+1,y+1,ds])
    info=dict(sha256=sourcehash,audio=audio,frames=count,seconds=float(v['duration']),lufs=loud,truePeak=peak,
              boundaries=bounds,reviewSimilarShots=similar,dhashes=[[format(q,'016x') for q in g] for g in groups])
    return [r[-1].strip() for r in frames],info,keys

def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('a','b','shots_a','shots_b','output'):
        p.add_argument(name,type=Path)
    p.add_argument('--split',type=int,required=True,help='first frame of shared tail, zero-based')
    a=p.parse_args()
    a.output.mkdir(parents=True, exist_ok=True)
    check(not any((a.output/name).exists() for name in ['verified.json','A-cuts.jpg','B-cuts.jpg']),
          'Select a new QA directory to avoid overwriting results')
    with ThreadPoolExecutor(2) as pool:
        jobs=[pool.submit(review,*params,a.output,label) for label,params in [('A',(a.a,a.shots_a)),('B',(a.b,a.shots_b))]]
        (fa,ma,ka),(fb,mb,kb)=[j.result() for j in jobs]
    check(0<a.split<len(fa)==len(fb),'Invalid shared tail')
    check(ma['audio']==mb['audio'],'Audio streams differ')
    check(len(ka)>=3 and kb==[ka[1],ka[0],*ka[2:]] and ka[:2]!=kb[:2],
          'Expected an exact swap of the first two shots')
    check(a.split==ka[0][3]+ka[1][3],'Split must follow shot two')

    different=[i for i,(x,y) in enumerate(zip(fa,fb)) if x!=y]
    check(different and max(different)<a.split,'Unexpected or missing visual difference')
    result={'A':ma,'B':mb,'firstDifferent':different[0],'lastDifferent':different[-1],'changedFrames':len(different),
            'sameTailFrames':len(fa)-a.split,'sameAAC':True,'checks':'Technical only. Review rights, marks, language, labels, CTA, evidence and copy separately.'}
    (a.output/'verified.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
    print({k:v for k,v in result.items() if k not in ('A','B')})
    print('Possible near-duplicates for review',ma['reviewSimilarShots'],mb['reviewSimilarShots'])
if __name__=='__main__':
    main()
