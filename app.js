(()=>{
'use strict'
const $=(s,d=document)=>d.querySelector(s)
const $$=(s,d=document)=>Array.from(d.querySelectorAll(s))
const on=(el,event,fn,opts)=>el?.addEventListener(event,fn,opts)
const root=document.documentElement, page=root.dataset.page,owner='rnsnwk-afk'
const home=page===owner
const prefs=matchMedia('(prefers-reduced-motion: reduce)'),light=matchMedia('(prefers-color-scheme: light)')
const remember=(k,v)=>{try{localStorage.setItem('sv:'+k,v)}catch{}}
const stored=k=>{try{return localStorage.getItem('sv:'+k)}catch{return null}}
const motion=()=>root.dataset.motion==='on'&&!prefs.matches
const isDay=()=>root.dataset.theme==='light'
const title=(el,v)=>{el.setAttribute('aria-label',v);el.title=v}
let hide
const say=m=>{const note=$('.notice');note.textContent=m;note.classList.add('on');clearTimeout(hide);hide=setTimeout(()=>note.classList.remove('on'),2600)}
const img=key=>key+(isDay()?'-light':'')+(page==='rizz-market'?(motion()?'.gif':'.png'):(motion()?'.svg':'-still.svg'))
function skin(){
 const sky=$('#sky')
 $('source',sky.parentElement).srcset=img('mini')
 sky.src=img('wide')
 for(let el of $$('img[data-dark]')){
  let next=isDay()?el.dataset.light:el.dataset.dark
  if(!motion())next=next.replace(/\.svg$/,'-still.svg')
  if(el.getAttribute('src')!==next)el.src=next
 }
 title($('#theme'),isDay()?'Включить тёмную тему':'Включить светлую тему')
 title($('#motion'),motion()?'Остановить анимацию':'Включить анимацию')
 $('meta[name="theme-color"]').content=isDay()?'#f6f9fb':'#0a1018'
 weather()
}
on($('#theme'),'click',()=>{root.dataset.theme=isDay()?'dark':'light';remember('theme',root.dataset.theme);skin()})
on($('#motion'),'click',()=>{
 if(prefs.matches)return say('Ограничение движения включено в системе')
 root.dataset.motion=motion()?'off':'on'
 remember('motion',root.dataset.motion);skin()
 say(motion()?'Анимация включена':'Анимация остановлена')
})
on(light,'change',()=>{if(!stored('theme')){root.dataset.theme=light.matches?'light':'dark';skin()}})
on(prefs,'change',()=>{root.dataset.motion=prefs.matches||stored('motion')==='off'?'off':'on';skin()})
on(window,'storage',e=>{
 if(e.key==='sv:theme'&&['light','dark'].includes(e.newValue))root.dataset.theme=e.newValue
 else if(e.key==='sv:motion')root.dataset.motion=prefs.matches||e.newValue==='off'?'off':'on'
 else return
 skin()
})
const nav=$('nav'),menu=$('#menuButton')
function navigation(show){
 nav.classList.toggle('open',show)
 menu.setAttribute('aria-expanded',String(show));title(menu,show?'Закрыть меню':'Открыть меню')
}
on(menu,'click',()=>navigation(!nav.classList.contains('open')))
on(document,'click',e=>{if(!menu.contains(e.target))navigation(false)})
on(document,'focusin',e=>{if(!menu.contains(e.target)&&!nav.contains(e.target))navigation(false)})
on(window,'keydown',e=>{if(e.key==='Escape'&&nav.classList.contains('open')){navigation(false);menu.focus()}})
const header=$('header')
function scroll(){header.classList.toggle('scroll',scrollY>8)}
on(window,'scroll',scroll,{passive:true});scroll()

const canvas=$('#season')
let raf,visible=true,weatherFrame=0
function weather(){
 cancelAnimationFrame(raf)
 const ctx=canvas.getContext('2d')
 if(!ctx)return
 const time=new Date(),season=Math.floor((time.getMonth()+1)%12/3)
 const w=canvas.width=Math.max(5,Math.round(canvas.clientWidth/2)),h=canvas.height=Math.max(5,Math.round(canvas.clientHeight/2))
 if(!motion()||!visible||document.hidden)return
 const dots=Array.from({length:Math.round(w/10)},(_,i)=>({x:i*53%w,y:i*31%h,dy:2+((i*23)%7),size:i%4===0?2:1}))
 let prev=performance.now()
 function frame(t){
  if(t-prev>44){
   const dt=Math.min(.1,(t-prev)/1000);prev=t
   weatherFrame+=dt
   ctx.clearRect(0,0,w,h)
   dots.forEach(({x,y,dy,size},i)=>{
    const breeze=Math.sin(i+weatherFrame*.7)
    let u=(x+weatherFrame*(season===2?.8:3.7)+breeze*3+w)%w,v=(y+weatherFrame*dy)%h
    if(season===2)v=y+6*breeze
    ctx.globalAlpha=.36+.25*Math.cos(i+weatherFrame*1.2)
    ctx.fillStyle=['#f4ffff','#ffacc6','#ffdc68','#ffab59'][season]
    ctx.fillRect(Math.floor(u),Math.floor(v),size,size)
    if(season===1||season===3)ctx.fillRect(Math.floor(u+Math.sign(breeze)),Math.floor(v+size),size,1)
   })
  }
  raf=requestAnimationFrame(frame)
 }
 raf=requestAnimationFrame(frame)
}
on(document,'visibilitychange',weather)
if('IntersectionObserver' in window)new IntersectionObserver(entries=>{visible=entries[0].isIntersecting;weather()}).observe(canvas)
if('ResizeObserver' in window)new ResizeObserver(weather).observe(canvas)
skin()

function carousel(rootEl,count,prev,next,show){
 let n=0,start
 const change=v=>{n=(v+count)%count;show(n)}
 on($(prev),'click',()=>change(n-1))
 on($(next),'click',()=>change(n+1))
 on(rootEl,'keydown',e=>{if(['ArrowLeft','ArrowRight'].includes(e.key)){e.preventDefault();change(n+(e.key==='ArrowLeft'?-1:1))}})
 on(rootEl,'touchstart',e=>{start=e.touches.length===1?e.touches[0]:null},{passive:true})
 on(rootEl,'touchend',e=>{
  if(!start)return
  let dx=e.changedTouches[0].clientX-start.clientX,dy=e.changedTouches[0].clientY-start.clientY
  if(Math.abs(dx)>58&&Math.abs(dx)>Math.abs(dy)*1.5)change(n+(dx<0?1:-1))
  start=null
 },{passive:true})
 return change
}
if(home){
 const slides=$$('[data-feature]'),dots=$$('[data-spot]')
 const choose=carousel($('#featured'),slides.length,'#prev','#next',n=>{
  slides.forEach((el,i)=>{el.hidden=i!==n;dots[i].setAttribute('aria-pressed',String(i===n))})
  $('#slideCount').textContent=String(n+1).padStart(2,'0')+' / '+String(slides.length).padStart(2,'0')
 })
 dots.forEach((el,i)=>on(el,'click',()=>choose(i)))
 const filters=$$('[data-filter]'),all=$$('[data-card]'),input=$('#filter')
 const search=new URLSearchParams(location.search)
 let category=search.has('demo')?'demo':search.get('category')||'all'
 if(!filters.some(b=>b.dataset.filter===category))category='all'
 let limit=9
 const match=card=>category==='all'||category==='demo'&&card.dataset.bot==='1'||category===card.dataset.category
 function show(change){
  let amount=0
  const words=input.value.toLowerCase().trim().split(/\s+/)
  all.forEach(card=>{
   const found=match(card)&&words.every(w=>card.dataset.keys.includes(w))
   if(found)amount++
   const visible=found&&amount<=limit
   if(change&&visible&&(card.hidden||change===true)&&motion())card.animate([{opacity:.3,transform:'translateY(6px)'},{opacity:1,transform:'none'}],{duration:320,delay:Math.min((amount-1)%9,6)*24,easing:'cubic-bezier(.18,.9,.25,1)'})
   card.hidden=!visible
  })
  $('#total').textContent=amount
  $('.nothing').hidden=amount!==0
  $('#more').hidden=limit>=amount
  $('#more').textContent='Показать ещё · '+Math.max(0,amount-limit)
  filters.forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.filter===category)))
 }
 function set(k){
  category=k;limit=9
  const url=new URL(location.href)
  url.searchParams.delete('category');url.searchParams.delete('demo')
  if(k==='demo')url.searchParams.set('demo','1')
  else if(k!=='all')url.searchParams.set('category',k)
  try{history.replaceState(null,'',url)}catch{}
  show(true)
 }
 for(let b of filters)on(b,'click',()=>set(b.dataset.filter))
 on($('#reset'),'click',()=>{input.value='';set('all');input.focus()})
 on(input,'input',()=>{limit=9;show(false)})
 on($('#more'),'click',()=>{const before=all.filter(c=>!c.hidden).length;limit+=12;show('more');all.filter(c=>!c.hidden)[before]?.querySelector('a')?.focus({preventScroll:true})})
 on(document,'keydown',e=>{
  if(e.ctrlKey||e.metaKey||e.altKey)return
  if(e.key==='/'&&document.activeElement!==input){
   e.preventDefault();input.focus();$('#catalog').scrollIntoView()
  }
 })
 show(false)
 const quote=$('#buildingName')
 for(const el of $$('[data-building]')){
  const reveal=()=>quote.textContent=el.getAttribute('aria-label')
  const leave=()=>quote.textContent='Выбери здание'
  on(el,'pointerenter',reveal);on(el,'focus',reveal);on(el,'pointerleave',leave);on(el,'blur',leave)
 }
}
for(const card of $$('.card'))on(card,'pointermove',e=>{
 if(e.pointerType!=='mouse'||!motion())return
 const box=card.getBoundingClientRect()
 card.style.setProperty('--sx',e.clientX-box.left+'px');card.style.setProperty('--sy',e.clientY-box.top+'px')
})
const lightbox=$('#lightbox'),zoom=$('.zoom'),view=$('#screen')
if(zoom){
 const shots=$$('[data-shot]')
 if(shots.length>1){
 const choose=carousel($('#screens'),shots.length,'#screenPrev','#screenNext',n=>{
  shots.forEach((el,i)=>el.setAttribute('aria-current',String(n===i)))
  view.src=shots[n].href;zoom.href=shots[n].href
  view.alt=shots[n].textContent
  if(motion())view.animate([{opacity:.4,transform:'scale(.985)'},{opacity:1,transform:'none'}],{duration:290,easing:'ease-out'})
  $('#screenCount').textContent=(n+1)+' / '+shots.length
 })
 shots.forEach((el,i)=>on(el,'click',e=>{e.preventDefault();choose(i)}))
 }
 on(zoom,'click',e=>{
  if(!lightbox.showModal)return
  e.preventDefault()
  $('#zoomed').src=view.src;$('#zoomed').alt=view.alt;lightbox.showModal()
 })
 on($('#closeZoom'),'click',()=>lightbox.close())
 on(lightbox,'click',e=>{if(e.target===lightbox)lightbox.close()})
}
on($('#copy'),'click',async()=>{
 const c=$('#command')
 try{await navigator.clipboard.writeText(c.textContent);say('Команда скопирована')}
 catch{const r=document.createRange();r.selectNodeContents(c);getSelection().removeAllRanges();getSelection().addRange(r);say('Команда выделена. Скопируй её.')}
})

const refresh=$('#refresh'),report=$('#report')
const date=key=>new Intl.DateTimeFormat('ru-RU',{day:'2-digit',month:'2-digit',year:'numeric',timeZone:'UTC'}).format(new Date(key))
const num=v=>Number(v).toLocaleString('ru-RU')
function metrics(values){
 $$('#metrics b').forEach((b,i)=>{
  const next=values[i]
  if(!Number.isFinite(next))return
  const start=Number(b.textContent.replace(/\s/g,''))||0
  if(start===next||!motion()){b.textContent=num(next);return}
  const at=performance.now()
  function step(t){
   const z=Math.max(0,Math.min(1,(t-at)/580))
   b.textContent=num(Math.round(start+(next-start)*(1-(1-z)**4)))
   if(z<1)requestAnimationFrame(step)
  }
  requestAnimationFrame(step)
 })
}
function links(items){
 const ul=$('#recent')
 ul.replaceChildren()
 for(const [caption,url,ts] of items){
  const a=document.createElement('a'),li=document.createElement('li'),time=document.createElement('time')
  a.href=url;a.textContent=caption;a.title=caption;time.textContent=date(ts);time.dateTime=ts
  li.append(a,time);ul.append(li)
 }
}
async function update(){
 refresh.disabled=true
 const cancel=new AbortController()
 const timeout=setTimeout(()=>cancel.abort(),15000)
 report.textContent='Запрашиваю открытые данные GitHub…'
 async function get(path){
  const response=await fetch('https://api.github.com/'+path,{signal:cancel.signal,credentials:'omit',referrerPolicy:'no-referrer',headers:{Accept:'application/vnd.github+json'}})
  if(!response.ok)throw new Error(String(response.status))
  return response.json()
 }
 try{
  if(home){
   const [user,all]=await Promise.all([get('users/'+owner),get('users/'+owner+'/repos?type=owner&per_page=100&sort=pushed')])
   const repos=all.filter(r=>r.owner?.login===owner&&!r.private)
   const total=key=>repos.reduce((n,r)=>n+r[key],0)
   metrics([user.public_repos,$$('[data-card][data-bot="1"]').length,user.followers,total('stargazers_count'),total('forks_count')])
   $('#updatesTitle').textContent='Недавние обновления'
   links(repos.filter(r=>r.pushed_at&&r.name!==owner).slice(0,3).map(r=>[r.name,'https://github.com/'+owner+'/'+encodeURIComponent(r.name)+'/commits/main/',r.pushed_at]))
  }else{
   const prefix='repos/'+owner+'/'+page
   const [data,commits,prs]=await Promise.all([get(prefix),get(prefix+'/commits?sha=main&per_page=100'),get(prefix+'/pulls?state=open&per_page=100')])
   metrics([commits.length,data.stargazers_count,data.forks_count,Math.max(0,data.open_issues_count-prs.length),prs.length])
   if(commits.length===100)$('#metrics b').textContent='100+'
   links(commits.slice(0,3).map(c=>[c.commit.message.split('\n')[0],'https://github.com/'+owner+'/'+page+'/commit/'+c.sha,c.commit.committer.date]))
  }
  report.textContent='Счётчики и последние изменения обновлены '+new Date().toLocaleString('ru-RU',{day:'numeric',month:'long',year:'numeric',hour:'2-digit',minute:'2-digit'})+'.'
 }catch(e){
  report.textContent=(['403','429'].includes(e.message)?'GitHub временно ограничил запросы.':'Не удалось связаться с GitHub.')+' Сохранены предыдущие значения.'
 }finally{clearTimeout(timeout);refresh.disabled=false}
}
on(refresh,'click',update)
if('IntersectionObserver' in window){
 const observer=new IntersectionObserver(entries=>{
  for(const e of entries)if(e.isIntersecting){
   if(motion()&&e.boundingClientRect.top>0&&scrollY>0)e.target.animate([{transform:'translateY(13px)',opacity:.35},{transform:'none',opacity:1}],{duration:470,easing:'cubic-bezier(.2,.75,.24,1)'})
   observer.unobserve(e.target)
  }
 },{rootMargin:'0px 0px 15px'})
 for(let el of $$('.section,.train'))observer.observe(el)
}
})()
