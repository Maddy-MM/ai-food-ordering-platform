const $ = selector => document.querySelector(selector)
const memory = sessionStorage
const defaults = {city:'Bengaluru', diet:'veg', budget:500, allergens:[]}
const diets = {veg:'Vegetarian', nonveg:'Non-vegetarian', jain:'Jain', eggetarian:'Eggetarian'}
let user = JSON.parse(memory.profile || 'null') || defaults
let token = memory.token || ''
let busy = false, review = '', mode = ''
const dialog = $('#auth'), form = $('#identity'), input = $('textarea')
const money = n => '₹' + n.toLocaleString('en-IN')
const labels = {
  view_cart:'Checking cart', search_restaurants:'Finding matches', get_menu:'Reading menu',
  add_to_cart:'Updating cart', preview_order:'Reviewing total', place_order:'Submitting approval',
  track_order:'Tracking order', cancel_order:'Cancelling order'
}
function node(parent, tag, text='', cls='') {
  const el = document.createElement(tag)
  el.textContent = text
  el.className = cls
  parent.append(el)
  return el
}
function button(parent, title, query, cls='') {
  const b = node(parent,'button',title,cls)
  b.onclick = () => send(query, title)
  return b
}
function profile() {
  $('#city').textContent = user.city
  $('#profile').textContent = [diets[user.diet],money(user.budget),...user.allergens.map(a=>'No '+a)].join(' · ')
  $('#account span').textContent = memory.member ? 'Account' : 'Sign in'
  $('#account').ariaLabel = $('#account span').textContent
  $('#restart').ariaLabel = 'New chat'
}
function notice(text) {
  $('#notice').textContent = text
  $('#notice').hidden = false
  setTimeout(()=>$('#notice').hidden=true,4000)
}
function reset() {
  for (const key of ['token','profile','member']) memory.removeItem(key)
  location.reload()
}
async function api(path, body) {
  const response = await fetch('/api/'+path,{
    signal: AbortSignal.timeout(90000),
    method:body ? 'POST':'GET',
    headers:{'Content-Type':'application/json',Authorization:'Bearer '+token},
    body:body ? JSON.stringify(body) : undefined
  })
  if (response.ok) return response
  const error = (await response.json().catch(() => ({}))).detail
  if(response.status===401 && token) {
    memory.removeItem('token')
    memory.removeItem('member')
    token=''
    profile()
    throw Error('Session expired. Please sign in again.')
  }
  if (typeof error === 'string') throw Error(error)
  if (Array.isArray(error)) {
    const field = error[0]?.loc?.at(-1) || 'your details'
    throw Error('Check ' + field + ' and try again.')
  }
  throw Error('Service unavailable. Check your cart and order status before trying again.')
}
async function identify(path, body) {
  token = (await (await api(path,body)).json()).token
  user = await (await api('me')).json()
  memory.token=token
  memory.profile=JSON.stringify(user)
  profile()
}
function openDialog(next) {
  if(busy) return
  mode = next
  $('#problem').textContent=''
  const guest=next==='guest', account=next==='account', signup=next==='signup'
  $('#heading').textContent = {guest:'Meal preferences',signup:'Create an account',login:'Welcome back',account:'Your account'}[next]
  $('#hint').textContent = account ? user.address+' · '+user.city : guest ?
    'Saving starts a fresh demo cart. Sign in to keep orders with your account.' :
    'Use your Twiggy account to keep your cart across visits.'
  for (const label of form.querySelectorAll('label')) {
    label.hidden = label.matches('.credentials') ? guest || account : label.matches('.signup') ? !signup : next==='login'
    const field=label.firstElementChild
    field.disabled=label.hidden || account
    field.required=!field.disabled && field.name!=='allergens'
    field.value=field.name==='allergens' ? user.allergens.join(', ') : user[field.name] ?? ''
  }
  form.elements.password.autocomplete=signup?'new-password':'current-password'
  $('#submitAuth').textContent={guest:'Save preferences',signup:'Create account',login:'Sign in',account:'Sign out'}[next]
  $('#switch').hidden=account
  $('#switch').textContent=next==='login'?'Create an account':'Sign in instead'
  if (!dialog.open) dialog.showModal()
}
$('#switch').onclick=()=>openDialog(mode==='login'?'signup':'login')
$('#close').onclick=()=>dialog.close()
$('#account').onclick=()=>openDialog(memory.member?'account':'login')
$('#preferences').onclick=$('#location').onclick=()=>openDialog(memory.member?'account':'guest')
form.onsubmit=async e=>{
  e.preventDefault()
  if(mode==='account') return reset()
  const fields=Object.fromEntries(new FormData(form))
  if(mode!=='login') {
    fields.budget=Number(fields.budget)
    fields.allergens=fields.allergens.split(',').map(s=>s.trim()).filter(Boolean)
  }
  $('#submitAuth').disabled=true
  try {
    await identify(mode==='guest'?'eval/token':mode,fields)
    if(mode!=='guest') memory.member='yes'
    location.reload()
  } catch(err) { $('#problem').textContent=err.message }
  finally { $('#submitAuth').disabled=false }
}
function drawCart(cart) {
  const count=cart.items.reduce((sum,d)=>sum+d.quantity,0)
  $('#empty').hidden=!!count
  $('#summary').hidden=!count
  $('#badge').textContent=count
  $('#mobileCart span').textContent='Cart · '+count
  $('#cost').textContent=money(cart.total)
  $('#eta').textContent=cart.eta_minutes+' min estimated delivery'
  $('#lines').replaceChildren()
  for (const dish of cart.items) {
    const row=node($('#lines'),'div','','line')
    const line=node(row,'div','','total')
    node(line,'strong',dish.name)
    node(line,'strong',money(dish.price*dish.quantity))
    const controls=node(row,'div','','controls')
    const cmd='/set '+dish.id+' '
    button(controls,'−',cmd+(dish.quantity-1)).ariaLabel='Reduce '+dish.name
    node(controls,'span',dish.quantity)
    button(controls,'+',cmd+(dish.quantity+1)).ariaLabel='Increase '+dish.name
  }
}
function showReview(parent, data) {
  review=data.key
  const box=node(parent,'div','','receipt')
  node(box,'h3',data.second?'Confirm again · over ₹2,000':'Review your order')
  for (const d of data.receipt.items) {
    const line=node(box,'div','','total')
    node(line,'span',d.quantity+' × '+d.name)
    node(line,'strong',money(d.price*d.quantity))
    node(box,'small',d.veg_type+' · Spice '+d.spice_level+'/5'+(d.allergens.length?' · Contains '+d.allergens.join(', '):''))
  }
  node(box,'small',data.receipt.address+' · '+data.receipt.eta_minutes+' min')
  node(box,'strong','Total '+money(data.receipt.total))
}
function showOptions(parent, options) {
  options.forEach((dish,index)=>{
    const b=node(parent,'button','','option')
    b.disabled = busy
    const detail=node(b,'span',dish.name)
    node(detail,'small',dish.restaurant+' · '+dish.eta_minutes+' min · ★ '+dish.rating)
    node(detail,'small',dish.veg_type+' · Spice '+dish.spice_level+'/5'+(dish.allergens.length?' · Contains '+dish.allergens.join(', '):''))
    node(b,'span','+ '+(dish.quantity>1?dish.quantity+' × ':'')+money(dish.price))
    b.onclick=()=>send('Add option '+(index+1),'Add '+dish.name)
  })
}
function setBusy(active) {
  busy = active
  $('#compose').setAttribute('aria-busy', String(active))
  const controls = '#compose button, #restart, #account, #location, #quickPrefs, #preferences, [data-query], .controls button'
  for (const control of document.querySelectorAll(controls)) control.disabled = active
}

async function send(message, display=message) {
  if(busy || !message.trim()) return
  setBusy(true)
  const sync=message==='/sync' || message==='/reset'
  const key=review
  review=''
  closeCart()
  document.querySelectorAll('.answer button').forEach(b=>b.disabled=true)
  const log=$('#messages')
  let answer,trace,reply,order
  const scroll=()=>$('#history').scrollTop=$('#history').scrollHeight
  if(!sync) {
    showConversation(true)
    node(log,'div',message.startsWith('/set ')?'Update quantity to '+message.split(' ')[2]:display,'user')
    answer=node(log,'div','','answer')
    node(answer,'strong','Genie')
    trace=node(answer,'div','','trace')
    reply=node(answer,'div','Thinking…')
    scroll()
  }
  let text=''
  function handle({type,data}) {
    if (type === 'cart') {
      drawCart(data)
      setBusy(true)
      return
    }
    if(type==='error') throw Error(data)
    if(sync) return
    if(type==='tool') {
      const call=node(trace,'span',labels[data] || data)
      call.title=data
      call.setAttribute('aria-label',data)
    }
    if(type==='model' && data.mode!=='openai') node(trace,'span',data.mode==='fallback'?'OpenAI unavailable · local mode':'Local mode')
    if(type==='review') showReview(answer,data)
    if(type==='options') showOptions(answer,data)
    if(type==='order') order=data
    if(type==='text') {
      answer.append(reply)
      text+=data
      reply.textContent=text
    }
    scroll()
  }
  try {
    if(!token) await identify('eval/token',defaults)
    const response=await api('chat',{message,review:key})
    const stream=response.body.pipeThrough(new TextDecoderStream())
    let buffer=''
    for await (const chunk of stream) {
      const lines=(buffer+chunk).split('\n')
      buffer=lines.pop()
      for(const line of lines) if(line) handle(JSON.parse(line))
    }
    if(review) {
      const actions=node(answer,'div','','actions')
      button(actions,'Yes, place order','yes','primary')
      button(actions,'No thanks','no')
    }
    if(order && !['CANCELLED','DELIVERED'].includes(order)) {
      const actions=node(answer,'div','','actions')
      button(actions,'Track order','track order','primary')
      if(['PLACED','ACCEPTED'].includes(order)) button(actions,'Cancel order','cancel order')
    }
  } catch(error) {
    review = ''
    const interrupted = ['TimeoutError', 'AbortError', 'TypeError'].includes(error.name)
    const reason = interrupted
      ? 'Connection interrupted. Check your cart and track any recent order before trying again.'
      : error.message
    if (reply) reply.textContent = reason
    else notice(reason)
  } finally {
    setBusy(false)
    for (const option of answer?.querySelectorAll('.option') || []) option.disabled = false
    if(!sync) scroll()
  }
}
const drawer = $('#cartDrawer')
const cartPanel = $('#cart')
const composer = $('.composer')

function showConversation(active) {
  const keepFocus = document.activeElement === input
  document.body.classList.toggle('browsing', !active)
  $('#welcome').hidden = active
  const destination = active ? $('.chat') : $('.hero')
  if (composer.parentElement !== destination) {
    destination.append(composer)
    if (keepFocus) input.focus({preventScroll: true})
  }
}

function closeCart() {
  if (drawer.open) drawer.close()
  $('main').append(cartPanel)
}

$('#quickPrefs').onclick = () => $('#preferences').click()
$('#mobileCart').onclick = () => {
  drawer.append(cartPanel)
  drawer.showModal()
}
$('#closeCart').onclick = closeCart
drawer.oncancel = closeCart
drawer.onclick = event => {
  if (event.target === drawer) closeCart()
}
matchMedia('(max-width: 800px)').onchange = closeCart
$('#restart').onclick=()=>{
  if(busy) return
  review=''
  $('#messages').replaceChildren()
  showConversation(false)
  $('#history').scrollTop=0
  input.value=''
  input.style.height = ''
  input.focus({preventScroll: true})
  if(token) send('/reset')
}
document.querySelectorAll('[data-query]').forEach(b=>b.onclick=()=>send(b.dataset.query))
$('#compose').onsubmit=e=>{
  e.preventDefault()
  if(!busy && input.value.trim()) {
    send(input.value.trim())
    input.value=''
    input.style.height=''
  }
}
input.oninput=()=>{
  input.style.height='auto'
  input.style.height=input.scrollHeight+'px'
}
input.onkeydown=e=>{
  if(e.key==='Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault()
    $('#compose').requestSubmit()
  }
}
profile()
if(token) send('/sync')
