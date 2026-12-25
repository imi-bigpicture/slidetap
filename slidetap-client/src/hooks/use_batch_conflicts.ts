//    Copyright 2026 SECTRA AB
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

import { useQuery } from '@tanstack/react-query'
import type { Batch } from 'src/models/batch'
import { BatchStatus } from 'src/models/batch_status'
import type { ConflictedSearchResult } from 'src/models/item_select'
import batchApi from 'src/services/api/batch.api'
import { queryKeys } from 'src/services/query_keys'

/** The batch's search results whose items depend on items deleted in other
 * batches. Asked for once the search is complete, and again each time it
 * completes. Empty until the server has said. */
export function useBatchConflicts(batch: Batch): ConflictedSearchResult[] {
  const searched = batch.status === BatchStatus.METADATA_SEARCH_COMPLETE
  const conflictsQuery = useQuery({
    queryKey: [...queryKeys.batch.conflicts(batch.uid), batch.status],
    queryFn: async () => await batchApi.getConflicts(batch.uid),
    enabled: searched,
  })
  if (!searched) {
    return []
  }
  return conflictsQuery.data ?? []
}
