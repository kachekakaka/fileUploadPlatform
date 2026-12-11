import { embeddedDeployment, embedPrefix } from '../embed/context'

export function pageLocation(path: string, query: Record<string, string> = {}) {
  return {
    path: embedPrefix + path,
    query: embeddedDeployment ? { ...query, deployment: embeddedDeployment } : query,
  }
}

export function detailPath(kind: 'works' | 'tasks' | 'batches', id: string) {
  return pageLocation('/' + kind + '/' + encodeURIComponent(id))
}
