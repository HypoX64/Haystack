import argparse
import hashlib
import json
import os
import subprocess
import sys
import time

# ffmpeg 3.4.6
from tqdm import tqdm,auto
from multiprocessing import Pool, Manager


# ---------------------------------util-------------------------------

def makedirs(path):
    if os.path.isdir(path):
        pass
    else:
        os.makedirs(path)
        print('makedir:',path)

def Traversal(filedir):
    file_list = []
    for root, dirs, files in os.walk(filedir):
        for file in files:
            file_list.append(os.path.join(root, file))
    return file_list


def is_img(path):
    ext = os.path.splitext(path)[1]
    ext = ext.lower()
    if ext in ['.jpg','.png','.jpeg','.bmp','.heif','.webp','.tiff','.tif']:
        return True
    else:
        return False

def is_video(path):
    ext = os.path.splitext(path)[1]
    ext = ext.lower()
    if ext in ['.mp4','.flv','.avi','.mov','.mkv','.wmv','.rmvb','.mts','.3gp','.ts']:
        return True
    else:
        return False

def is_imgs(paths):
    tmp = []
    for path in paths:
        if is_img(path):
            tmp.append(path)
    return tmp

def is_videos(paths):
    tmp = []
    for path in paths:
        if is_video(path):
            tmp.append(path)
    return tmp  


def args2cmd(args):
    cmd = ''
    for arg in args:
        cmd += (arg+' ')
    return cmd

def run(args,mode = 0):

    if mode == 0:
        cmd = args2cmd(args)
        # print(cmd)
        return os.system(cmd)

    elif mode == 1:
        '''
        out_string = os.popen(cmd_str).read()
        For chinese path in Windows
        https://blog.csdn.net/weixin_43903378/article/details/91979025
        '''
        cmd = args2cmd(args)
        stream = os.popen(cmd)._stream
        sout = stream.buffer.read().decode(encoding='utf-8')
        return sout

    elif mode == 2:
        cmd = args2cmd(args)
        p = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        sout = p.stdout.readlines()
        return sout

def get_md5_from_file(path,blocksize=1024*1024):
    try:
        f = open(path, "rb")
        f.seek(0)
        data = f.read(blocksize)
        md5_value = hashlib.md5(data).hexdigest()
    except:
        md5_value = '0'
    return md5_value

def write_json(json_path,dict_data):
    with open(json_path,'w') as f:
        json.dump(dict_data,f,indent=4,ensure_ascii=False)

def get_size_from_dir(dir):
    cmd = ['du -s "{}"'.format(dir)]
    out_string = run(cmd,mode=1)
    gb = int(out_string.split('\t')[0])/1024/1024
    return gb

# ---------------------------------ffmpeg-------------------------------
def get_video_infos(videopath):
    args =  ['ffprobe -v quiet -print_format json -show_format -show_streams', '-i', '"'+videopath+'"']
    out_string = run(args,mode=1)
    infos = json.loads(out_string)
    try:
        fps = eval(infos['streams'][0]['avg_frame_rate'])
        width = int(infos['streams'][0]['width'])
        height = int(infos['streams'][0]['height'])
        codec_name = infos['streams'][0]['codec_name'] #  h264 hevc
    except Exception as e:
        fps = eval(infos['streams'][1]['r_frame_rate'])
        width = int(infos['streams'][1]['width'])
        height = int(infos['streams'][1]['height'])
        codec_name = infos['streams'][1]['codec_name']

    duration = float(infos['format']['duration'])
    bit_rate = int(infos['format']['bit_rate'])//1024

    return fps,duration,height,width,bit_rate,codec_name


def video_ok(videopath,expect_duration,tolerance=1.0):
    '''check whether the video is a complete file: probe ok and duration matches the source'''
    if not os.path.isfile(videopath) or os.path.getsize(videopath)==0:
        return False
    try:
        fps,duration,height,width,bit_rate,codec_name = get_video_infos(videopath)
    except Exception as e:
        print('cannot probe video:',videopath)
        return False
    tolerance = max(tolerance,expect_duration*0.01)
    return abs(expect_duration-duration)<tolerance


parser=argparse.ArgumentParser()
parser.add_argument("--dir",type=str,default='',help="Dir to save 'data'")
parser.add_argument("--output",type=str,default='./tmp',help="")
parser.add_argument("--cover", action='store_true', help='!!!Overwrites the current file!!!')
parser.add_argument("--no_json", action='store_true', help='do not use json skip')
parser.add_argument("--cover_thr", type=float,default=0.7,help="cover when output_size/input_size < cover_thr")
parser.add_argument("--y", action='store_true', help='')
parser.add_argument("--q", action='store_true', help='')
parser.add_argument("--bin", type=str, default='',help='where is the ffmpeg /usr/local/bin/ /bin:/usr/bin:/usr/local/bin')
parser.add_argument("--max_rate_l1",type=float,default=0.002,help="max_bit_rate  0.0020 -> 1080P 4147kbps")
parser.add_argument("--max_rate_l2",type=float,default=0.005,help="max_bit_rate  0.0050 -> 1080P 10368kbps")
parser.add_argument("--max_size",type=int,default=9999,help="if video min(h,w) >max_size, resize it to 1/2")
parser.add_argument("--min_skip_storage",type=float,default=0.01,help="skip when storage <")
parser.add_argument("--r",type=str,default='',help="")
parser.add_argument("--preset",type=str,default='veryfast',help="")
parser.add_argument("--crf",type=str,default='23',help="")
parser.add_argument("--vcodec",type=str,default='libx265',help="libx265 | libx264 | av1 | libt265")
parser.add_argument("--acodec",type=str,default='aac',help="aac | copy")
parser.add_argument("--more",type=str,default='',help="more parser like: -s 1920x1080 -pix_fmt yuv420p")
parser.add_argument("--pool",type=int,default=1,help="")
parser.add_argument("--sr",type=int,default=1,help="")
parser.add_argument("--tve",type=str,default='None',help="tve-gpu/uvnetv3_20260511_fc01_sd098 | tve-cpu/cpuai_l")
parser.add_argument("--tve_bin",type=str,default='/home/hypo/TVE',help="")
parser.add_argument("--tve_lib",type=str,default='/home/hypo/TVE/tve-lib-zx',help="")

'''
 -f mp4
 -c:v libx265 -preset veryfast -crf 25.0
 -c:a libfdk_aac
 -sn -tune:v none -b:a 192k
'''
opt = parser.parse_args()
if opt.dir == '':
    print('Please input parser. -h')
if opt.tve != 'None':
    opt.vcodec = 'libt265'
opt.dir = os.path.abspath(opt.dir)
script_dir = os.path.dirname(os.path.abspath(__file__))
json_path = os.path.join(script_dir,'video.json')
if not os.path.isfile(json_path):
    _data = {'easy_processed':{}}
    with open(json_path,'w') as f:
        json.dump(_data,f,indent=4)
with open(json_path,'r') as f:
    video_processed_infos = json.load(f)

l2_codec_type = ['h265','hevc','av1']
file_paths = Traversal(opt.dir)
video_paths = is_videos(file_paths)
befor_video_num = len(video_paths)
originalstorage = get_size_from_dir(opt.dir)

deal_list = {}
print('Reading video info...')
for path in tqdm(video_paths):
    if opt.no_json or path not in video_processed_infos['easy_processed']:
        md5_value = get_md5_from_file(path)
        if opt.no_json or md5_value not in video_processed_infos:
            try:
                fps,duration,height,width,bit_rate,codec_name = get_video_infos(path)
            except:
                print('failed to get infos:',path)
                continue
            
            is_need_deal = False
            
            isresize = False
            if min(height,width)>opt.max_size and opt.sr==1:
                isresize = True
            storage = round(os.path.getsize(path)/(1024*1024*1024),3)
            
            if ((codec_name not in l2_codec_type) and (bit_rate>height*width*opt.max_rate_l1) or \
                (codec_name in l2_codec_type and bit_rate>height*width*opt.max_rate_l2) or \
                isresize or opt.sr!=1) and storage>opt.min_skip_storage:
                deal_list[path] = {'fps':round(fps,2),'duration':round(duration,1),'size':str(width)+'x'+str(height),
                                'bit_rate':str(bit_rate)+'kbps','codec':codec_name,'need_resize':isresize,
                                'sr':str(opt.sr), 'tve':str(opt.tve), 'storage':storage }
                is_need_deal = True
            
            if not is_need_deal:
                video_processed_infos[md5_value] = {
                    'name':os.path.basename(path),
                    'fps':round(fps,2),
                    'duration':round(duration,1),
                    'size':str(width)+'x'+str(height),
                    'bit_rate':str(bit_rate)+'kbps',
                    'codec_name':codec_name,
                    'storage':storage
                }
                video_processed_infos['easy_processed'][path]=1
write_json(json_path,video_processed_infos)

print('Video need to ecodec:')
cnt = 1
for k in deal_list:
    print('%05d'%cnt,k,deal_list[k])
    cnt+=1
print('All video: {}, will process video: {}'.format(befor_video_num,len(deal_list)))

if not opt.y:
    print('Do you want to ecodec?  Y/N')
    choose = input().strip()
    choose = str(choose.replace("'","")).lower()
    if choose in ['n','no','none']:
        print('Exit.')
        sys.exit(0)

print('Begin ecodec...') 
makedirs(opt.output)

def process_one_video(path,video_processed_infos):
    if path[0] in ['/','.']:
        save_path = os.path.join(opt.output,path[1:])
    elif path[0] in ['..']:
        save_path = os.path.join(opt.output,path[2:])
    else:
        save_path = os.path.join(opt.output,path)
    filepath,filename = os.path.split(save_path)
    if not filename.lower().endswith('.mp4'):
        filename = filename+'.mp4'
    save_path = os.path.join(filepath,filename)  
    makedirs(os.path.split(save_path)[0])
    # encode into a tmp file (.part is not treated as video), rename to save_path only when ffmpeg succeeds
    tmp_path = save_path + '.part'
    
    ffmpeg = 'ffmpeg -y'
    if opt.q:
        ffmpeg += ' -loglevel quiet'
    
    if opt.bin != '':
        ffmpeg = 'PATH='+opt.bin+' && '+ffmpeg
    if opt.vcodec =='libt265':
        ffmpeg = 'export LD_LIBRARY_PATH={}:{}:$LD_LIBRARY_PATH && {}'.format(opt.tve_bin,opt.tve_lib,os.path.join(opt.tve_bin,'ffmpeg'))
    args = [ffmpeg, '-i', '"'+path+'"']

    args+=['-vsync','2']
    if opt.more != '':
        args+=[opt.more]
    
    scale_str = 'null'
    if (deal_list[path]['need_resize']):
        scale_str = 'scale=iw/2:ih/2:flags=bicubic'
    if (deal_list[path]['sr']!=1):
        scale_str = 'scale=iw*{}:ih*{}:flags=bicubic'.format(deal_list[path]['sr'],deal_list[path]['sr'])
    if opt.tve=='None':
        args+=['-vf',scale_str] 
    else:
        args+=['-vf',scale_str+','+'tvefilter=mdir={}/{}:global_sp_ratio=1.0:global_af_ratio=1.0:face_sp_ratio=1.0:face_af_ratio=1.0:log=info:gpu=0:device_type=2'.format(opt.tve_bin,opt.tve)]
    
    if opt.vcodec in ['libx265','libx264']:
        args+=['-vcodec',opt.vcodec]
        args+=['-preset',opt.preset]
        args+=['-crf',opt.crf]
    elif opt.vcodec =='libt265':
        args+=['-vcodec','libt265']
        args+=['-t265-params', 'preset=3:keyint=256:crf={}:ai-protect=1:ai-protect-arnr=0:ai-protect-qp0=3:ai-protect-qp1=3:ai-protect-tu=0:ai-protect-level=1:ai-detect-num0=4:ai-detect-num1=4:ai-expand-down=0.25'.format(opt.crf)]
    
    args+=['-acodec',opt.acodec]
    
    if opt.acodec != 'copy':
        args+=['-b:a','192k']
    if opt.r != '':
        args+=['-r',opt.r]
    args+=['-f','mp4','"'+tmp_path+'"']
    if not opt.q:
        print(args)
    run_flag = True
    if os.path.exists(save_path):
        if video_ok(save_path,deal_list[path]['duration']):
            print('The video has been processed, skip...')
            run_flag = False
        else:
            print('Broken output found, remove and re-encode:',save_path)
            try:
                os.remove(save_path)
            except OSError:
                pass
    if run_flag:    
        ret = run(args)
        if ret != 0 or not os.path.isfile(tmp_path) or os.path.getsize(tmp_path)==0:
            print('ffmpeg failed (exit code {}), discard tmp file:'.format(ret),path)
            if os.path.isfile(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            return
        if not video_ok(tmp_path,deal_list[path]['duration']):
            print('output video is incomplete, discard:',tmp_path)
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            return
        os.replace(tmp_path,save_path)
    processed_storage = round(os.path.getsize(save_path)/(1024*1024*1024),3) # gb
    time.sleep(1)
    
    # mv
    if opt.cover:
        new_path = save_path
        try:
            if (processed_storage>0.001 and processed_storage/deal_list[path]['storage']<opt.cover_thr) or\
                opt.sr!=1 or opt.tve !='None':
                # update json
                md5_value = get_md5_from_file(new_path)
                try:
                    fps,duration,height,width,bit_rate,codec_name = get_video_infos(new_path)
                except:
                    print('failed to get infos:',new_path)
                video_processed_infos[md5_value] = {
                    'name':os.path.basename(new_path),
                    'fps':round(fps,2),
                    'duration':round(duration,1),
                    'size':str(width)+'x'+str(height),
                    'bit_rate':str(bit_rate)+'kbps',
                    'codec_name':codec_name,
                    'storage':processed_storage
                }
                video_processed_infos['easy_processed'][os.path.join(os.path.split(path)[0],os.path.basename(new_path))]=1
                
                # move and del
                args = ['rm -r ','"'+path+'"']
                if run(args) != 0:
                    print('rm failed, keep the processed file in output dir:',new_path)
                    return
                args = ['mv','"'+new_path+'"','"'+os.path.split(path)[0]+'"']
                if run(args) != 0:
                    print('mv failed, the processed file is still in output dir:',new_path)
            else:
                args = ['rm -r ','"'+new_path+'"']
                run(args)
        except:
            pass
    return

def mycallback(arg):
    '''get the image data and update pbar'''
    pbar.update(1)
    time.sleep(0.1)

pbar = tqdm(total=len(deal_list))

pool = Pool(opt.pool)
with Manager() as manager:
    video_processed_infos = manager.dict(video_processed_infos)
    for i,path in enumerate(deal_list):
        pool.apply_async(process_one_video, args=(path,video_processed_infos),callback=mycallback)
    pool.close()
    pool.join()
    video_processed_infos = dict(video_processed_infos)
subprocess.run('stty echo', shell=True, check=True)
time.sleep(1)
pbar.close()

write_json(json_path,video_processed_infos)
print('Done.')
after_video_num = len(is_videos(Traversal(opt.dir)))
if after_video_num != befor_video_num:
    print('after_video_num != befor_video_num, please check')
    print('befor_video_num:',befor_video_num)
    print('after_video_num:',after_video_num)

finalstorage = get_size_from_dir(opt.dir)
print('Original Size:%.3fGB'%originalstorage,
      ' Final Size:%.3fGB'%finalstorage,
      ' Reduce:%.3f'%((originalstorage-finalstorage)/originalstorage*100)+'%')
