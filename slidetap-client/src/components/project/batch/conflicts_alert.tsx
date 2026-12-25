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

import { Alert, Stack } from '@mui/material'
import type { ReactElement } from 'react'
import type { Batch } from 'src/models/batch'
import type { ConflictedSearchResult } from 'src/models/item_select'
import ConflictsTable from './conflicts_table'

interface ConflictsAlertProps {
  batch: Batch
  /** The search results of the batch in conflict. */
  conflicts: ConflictedSearchResult[]
  /** The step that can not start until they are decided, as its button
   * names it. */
  step: string
  canDecide: boolean
}

/** Why a step that processes images can not start: search results of the
 * batch depend on items deleted in other batches, listed to be restored or
 * deleted here, as on the Search page. Nothing while there are none. */
export default function ConflictsAlert({
  batch,
  conflicts,
  step,
  canDecide,
}: ConflictsAlertProps): ReactElement | null {
  const count = conflicts.length
  if (count === 0) {
    return null
  }
  return (
    <Stack spacing={1}>
      <Alert severity="warning">
        {`${count} search result${
          count === 1 ? ' depends' : 's depend'
        } on items deleted in other batches. Restore or delete ${
          count === 1 ? 'it' : 'them'
        } before ${step} can start.`}
      </Alert>
      <ConflictsTable batch={batch} conflicts={conflicts} canDecide={canDecide} />
    </Stack>
  )
}
