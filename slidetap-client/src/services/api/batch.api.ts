//    Copyright 2024 SECTRA AB
//
//    Licensed under the Apache License, Version 2.0 (the "License");
//    you may not use this file except in compliance with the License.
//    You may obtain a copy of the License at
//
//        http://www.apache.org/licenses/LICENSE-2.0
//
//    Unless required by applicable law or agreed to in writing, software
//    distributed under the License is distributed on an "AS IS" BASIS,
//    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
//    See the License for the specific language governing permissions and
//    limitations under the License.

import type { Batch, BatchCreate, BatchStoringProgress } from 'src/models/batch'
import type { BatchStatus } from 'src/models/batch_status'
import type {
  ItemSelectResult,
  ConflictedSearchResult,
  RestoreDeletedDependencies,
} from 'src/models/item_select'
import { BatchValidation } from 'src/models/validation'
import type {
  BatchVerification,
  VerificationEntry,
  VerificationDecision,
  VerificationRound,
  VerificationRoundCreate,
} from 'src/models/verification'

import {
  delete_,
  get,
  parseJsonResponse,
  post,
  postFile,
} from 'src/services/api/api_methods'

const batchApi = {
  create: async (batch: BatchCreate) => {
    const response = await post('batches/create', batch)
    return await parseJsonResponse<Batch>(response)
  },

  update: async (batch: Batch) => {
    const response = await post(`batches/batch/${batch.uid}`, batch)
    return await parseJsonResponse<Batch>(response)
  },

  get: async (batchUid: string) => {
    const response = await get(`batches/batch/${batchUid}`)
    return await parseJsonResponse<Batch>(response)
  },

  getBatches: async (projectUid?: string, status?: BatchStatus) => {
    const params = new URLSearchParams()
    if (projectUid !== undefined) {
      params.append('project_uid', projectUid)
    }
    if (status !== undefined) {
      params.append('status', status.toString())
    }
    const url = 'batches' + (params.size > 0 ? '?' + params.toString() : '')
    const response = await get(url)
    return await parseJsonResponse<Batch[]>(response)
  },

  delete: async (batchUid: string) => {
    return await delete_(`batches/batch/${batchUid}`)
  },

  uploadBatchFile: async (batchUid: string, file: File) => {
    const response = await postFile(`batches/batch/${batchUid}/uploadFile`, file)
    return await parseJsonResponse<Batch>(response)
  },

  preProcess: async (batchUid: string) => {
    const response = await post(`batches/batch/${batchUid}/pre_process`)
    return await parseJsonResponse<Batch>(response)
  },

  process: async (batchUid: string) => {
    const response = await post(`batches/batch/${batchUid}/process`)
    return await parseJsonResponse<Batch>(response)
  },

  getStoringProgress: async (batchUid: string) => {
    const response = await get(`batches/batch/${batchUid}/storing`)
    return await parseJsonResponse<BatchStoringProgress>(response)
  },

  getValidation: async (batchUid: string) => {
    const response = await get(`batches/batch/${batchUid}/validation`)
    return await parseJsonResponse<BatchValidation>(response)
  },

  complete: async (batchUid: string) => {
    const response = await post(`batches/batch/${batchUid}/complete`)
    return await parseJsonResponse<Batch>(response)
  },

  reopen: async (batchUid: string) => {
    const response = await post(`batches/batch/${batchUid}/reopen`)
    return await parseJsonResponse<Batch>(response)
  },

  /** Search results of the batch whose items depend on items deleted in
   * other batches. */
  getConflicts: async (batchUid: string) => {
    const response = await get(`batches/batch/${batchUid}/conflicts`)
    return await parseJsonResponse<ConflictedSearchResult[]>(response)
  },

  /** Restore the deleted items that search results of the batch depend on,
   * with the items that depend on them. Frozen items restored are moved into
   * the batch. */
  restoreDeletedDependencies: async (
    batchUid: string,
    value: RestoreDeletedDependencies,
  ) => {
    const response = await post(
      `batches/batch/${batchUid}/conflicts/restore-dependencies`,
      value,
    )
    return await parseJsonResponse<ItemSelectResult>(response)
  },

  /** Store the images of a locked batch into its own bundle. Also resumes
   * storing. */
  storeAlone: async (batchUid: string) => {
    const response = await post(`batches/batch/${batchUid}/store`)
    return await parseJsonResponse<Batch>(response)
  },

  /** Export the metadata of a batch stored on its own into its bundle. */
  exportAlone: async (batchUid: string) => {
    const response = await post(`batches/batch/${batchUid}/export`)
    return await parseJsonResponse<Batch>(response)
  },

  /** How verifying the batch stands: what was drawn, what was decided, and
   * what holds the batch back from being completed. */
  getVerification: async (batchUid: string) => {
    const response = await get(`batches/batch/${batchUid}/verification`)
    return await parseJsonResponse<BatchVerification>(response)
  },

  /** Draw review units of the batch at random to verify. */
  drawVerificationRound: async (batchUid: string, request: VerificationRoundCreate) => {
    const response = await post(
      `batches/batch/${batchUid}/verification/rounds`,
      request,
    )
    return await parseJsonResponse<VerificationRound>(response)
  },

  /** Pass or fail a unit drawn for verification. */
  decideVerification: async (entryUid: string, decision: VerificationDecision) => {
    const response = await post(`batches/verification/${entryUid}`, decision)
    return await parseJsonResponse<VerificationEntry>(response)
  },

  remap: async (batchUid: string) => {
    return await post(`batches/batch/${batchUid}/remap`)
  },
}

export default batchApi
