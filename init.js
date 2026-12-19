(()=>{
 const doc=document.documentElement
 const read=key=>{try{return localStorage.getItem('sv:'+key)}catch{return null}}
 const theme=read('theme')
 doc.dataset.theme=['dark','light'].includes(theme)?theme:matchMedia('(prefers-color-scheme: light)').matches?'light':'dark'
 doc.dataset.motion=matchMedia('(prefers-reduced-motion: reduce)').matches||read('motion')==='off'?'off':'on'
 doc.classList.add('js')
})()
