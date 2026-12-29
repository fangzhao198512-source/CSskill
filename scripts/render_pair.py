"""Burn a common English caption track and one audio mix into two local hooks.
Take an approved, manually framed, silent A cut and its shot log. Swap the first
two shots for B and copy A's shared tail without re-encoding it.
"""
import argparse, csv, hashlib, json, math, os, re, shutil, subprocess as sp, sys
from fractions import Fraction
from pathlib import Path

def require(ok, reason):
    if not ok:
        raise ValueError(reason)
def ff(*args):
    sp.run(['ffmpeg','-nostdin','-loglevel','error','-n','-xerror','-threads','3','-filter_complex_threads','2',*args],
           check=True,stdin=sp.DEVNULL,timeout=600)
def streams(path):
    data=sp.check_output(['ffprobe','-v','error','-protocol_whitelist','file','-i',str(path),
                          '-show_streams','-of','json'],timeout=60,stdin=sp.DEVNULL)
    return json.loads(data)['streams']

def check_inputs(src, sound, shade, frames):
    tracks=streams(src)
    require(len(tracks)==1 and tracks[0]['codec_type']=='video','Provide a silent video with no audio track')
    v=tracks[0]
    require((v['width'],v['height'])==(1080,1920) and
            Fraction(v['avg_frame_rate'])==Fraction(v['r_frame_rate'])==30,'Expected 1080x1920 at 30 fps')
    require(int(v.get('nb_frames',-1))==frames,'Frame count differs from shot log')
    mix=streams(sound)
    require(len(mix)==1 and mix[0]['codec_name']=='aac' and
            abs(float(mix[0]['duration'])-frames/30)<.05,'Use a full length AAC mix in an M4A container')
    mask=streams(shade)
    require(len(mask)==1 and mask[0]['codec_name']=='png' and
            (mask[0]['width'],mask[0]['height'])==(1080,1920) and
            mask[0]['pix_fmt'] in {'rgba','rgba64be','ya8','ya16be','pal8'},'Use an RGBA 1080x1920 PNG overlay')

def check_captions(ass, phone):
    require(re.fullmatch(r'\+[1-9][0-9]{7,14}',phone),'Check receiver in subtitles')
    dialogue=[line.split(',',9)[-1] for line in ass.splitlines() if line.lstrip().startswith('Dialogue:')]
    text='\n'.join(re.sub(r'\{[^}]*\}', '',s) for s in dialogue)
    phones={re.sub(r'[ \t()-]', '',n) for n in re.findall(r'\+[0-9](?:[ \t()-]*[0-9]){7,}',text)}
    require(phones=={phone},'Check receiver in subtitles')
    require(not re.search(r'[\u3400-\u9fff\u1ea0-\u1ef9]',text),'Check non-English text in captions')

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for x in ['silent_a','log_a','captions','shade','mix_aac','dest']:
        parser.add_argument(x,type=Path)
    parser.add_argument('--phone',required=True)
    parser.add_argument('--dedup',type=Path,help='Require a successful dedup summary.json for this exact A log')
    args=parser.parse_args()
    src,log,captions,shade,sound,out=[f.resolve() for f in (args.silent_a,args.log_a,args.captions,args.shade,args.mix_aac,args.dest)]
    require(all(f.is_file() for f in (src,log,captions,shade,sound)),'Missing local input')
    if args.dedup:
        report=json.loads(args.dedup.read_text(encoding='utf-8-sig'))
        require(report.get('status')=='ok' and
                report.get('shots_sha256')==hashlib.sha256(log.read_bytes()).hexdigest(),
                'Missing, stale or blocked dedup approval for A log')
    ass=captions.read_text(encoding='utf-8-sig')
    check_captions(ass,args.phone)

    with log.open(encoding='utf-8-sig',newline='') as f:
        rows=list(csv.DictReader(f))
    require(3<=len(rows)<=48,'Need two opening shots and a common body')
    n=0
    for r in rows:
        require(math.isfinite(float(r['end'])) and 0<=float(r['start'])<float(r['end']),'Invalid source interval')
        require(n==int(r['start_frame']) and int(r['frames'])>=3,'Invalid in point')
        n+=int(r['frames'])
        require(n==int(r['end_frame_exclusive']) and re.fullmatch('[a-fA-F0-9]{64}',r['hash']),'Check source log')
    x=int(rows[0]['frames'])
    z=x+int(rows[1]['frames'])
    require(z<min(30*10,n),'Compare only the hook')
    check_inputs(src,sound,shade,n)
    out.mkdir(parents=True,exist_ok=False)
    os.chdir(out)
    shutil.copyfile(captions,'type.ass')
    shutil.copyfile(log,'A.csv')
    with open('B.csv','w',encoding='utf-8-sig',newline='') as f:
        cols=list(dict.fromkeys([*rows[0],'shot','timeline_start','timeline_end','reuse']))
        w=csv.DictWriter(f,fieldnames=cols)
        w.writeheader()
        pos=0
        for i,r in enumerate([rows[1],rows[0],*rows[2:]]):
            end=pos+int(r['frames'])
            w.writerow(dict(r,shot=i+1,timeline_start=round(pos/30,6),timeline_end=round(end/30,6),
                            start_frame=pos,end_frame_exclusive=end,reuse='controlled A/B hook swap'))
            pos=end
    for a in (True,False):
        head='[0:v]setpts=N/30/TB[fg]' if a else (
            f'[0:v]split=2[p][q];[q]trim=start_frame={x}:end_frame={z},setpts=N/30/TB[second];'
            f'[p]trim=end_frame={x},setpts=N/30/TB[first];[second][first]concat=n=2:v=1:a=0,setpts=N/30/TB[fg]')
        graph=head+';[fg][1:v]overlay=0:0,ass=type.ass,format=yuv420p[v]'
        inputs=['-protocol_whitelist','file','-i',str(src),'-protocol_whitelist','file','-i',str(shade),'-protocol_whitelist','file','-i',str(sound)]
        opts=['-map','2:a:0','-c:a','copy','-movflags','+faststart','A.mp4'] if a else ['-frames:v',str(z),'-an','open.mp4']
        ff(*inputs,'-filter_complex',graph,'-map','[v]','-map_metadata','-1','-c:v','libx264','-preset','fast','-crf','17.5',
           '-threads','5','-g','60','-force_key_frames',f'expr:eq(n,{z})','-x264-params','scenecut=0:open-gop=0',
           '-r','30','-color_primaries','bt709','-color_trc','bt709','-colorspace','bt709',*opts)
    ff('-ss',str(z/30),'-i','A.mp4','-map','0:v:0','-c','copy','-an','tail.mp4')
    Path('swap.txt').write_text(f"file 'open.mp4'\nduration {z/30:.9f}\nfile 'tail.mp4'\n")
    ff('-f','concat','-safe','1','-i','swap.txt','-i','A.mp4','-map','0:v:0','-map','1:a:0','-map_metadata','-1',
       '-c','copy','-movflags','+faststart','B.mp4')
    ff('-ss',str(min(25,x//2)/30),'-i','A.mp4','-frames:v','1','-q:v','1','cover.jpg')
    sp.run([sys.executable,str(Path(__file__).resolve().with_name('verify_pair.py')),'A.mp4','B.mp4','A.csv','B.csv','qa','--split',str(z)],check=True)
if __name__=='__main__':
    main()
