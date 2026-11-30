// The entry URL identifies the workspace for the lifetime of this document.
export const embedPrefix = location.pathname.startsWith('/embed/app/') ? '/embed/app'
  : location.pathname.startsWith('/embed/') ? '/embed' : ''

const bindings = new URLSearchParams(location.search).getAll('deployment')
export const embeddedDeployment = embedPrefix && bindings.length === 1 &&
  /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(bindings[0])
  ? bindings[0] : undefined

export const initialBindingError = !embedPrefix || embeddedDeployment ? ''
  : bindings.length ? 'MuMu 提供的上传部署编号无效，请检查工作区绑定'
  : '此 MuMu 工作区尚未绑定上传平台'
