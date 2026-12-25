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

import Button from '@mui/material/Button'
import Grid from '@mui/material/Grid'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import React from 'react'
import { ImageTable } from 'src/components/table/image_table'
import { useError } from 'src/contexts/error/error_context'
import { useBatchConflicts } from 'src/hooks/use_batch_conflicts'
import { Action } from 'src/models/action'
import { Batch } from 'src/models/batch'
import { BatchStatus } from 'src/models/batch_status'
import { ImageStatus } from 'src/models/image_status'
import { Image } from 'src/models/item'
import type { Project } from 'src/models/project'
import batchApi from 'src/services/api/batch.api'
import itemApi from 'src/services/api/item_api'
import { queryKeys } from 'src/services/query_keys'
import { useProjectActions } from '../../../contexts/project_actions/project_actions_context'
import { useSchemaContext } from '../../../contexts/schema/schema_context'
import ConflictsAlert from './conflicts_alert'
import RemovedItemsDialog from './removed_items_dialog'

interface PreProcessImagesProps {
  project: Project
  batch: Batch
}

function PreProcessImages({
  project,
  batch,
}: PreProcessImagesProps): React.ReactElement {
  return (
    <Grid
      container
      spacing={1}
      sx={{ justifyContent: 'flex-start', alignItems: 'flex-start' }}
    >
      {batch.status === BatchStatus.METADATA_SEARCH_COMPLETE ? (
        <StartPreProcessImages project={project} batch={batch} />
      ) : (
        <PreprocessImagesProgress project={project} batch={batch} />
      )}
    </Grid>
  )
}

export default PreProcessImages

interface StartPreProcessImagesProps {
  project: Project
  batch: Batch
}

function StartPreProcessImages({
  project,
  batch,
}: StartPreProcessImagesProps): React.ReactElement {
  const queryClient = useQueryClient()
  const [starting, setStarting] = React.useState(false)
  const [confirmOpen, setConfirmOpen] = React.useState(false)
  // Refused for a project on a root schema the image pipeline does not support.
  const { edit: canProcessImages } = useProjectActions()

  const startProjectMutation = useMutation({
    mutationFn: (batchUid: string) => {
      return batchApi.preProcess(batchUid)
    },
    onSuccess: (updatedBatch) => {
      queryClient.setQueryData(queryKeys.batch.detail(batch.uid), updatedBatch)
    },
  })

  // Refused by the server until they are decided: once pre-processing starts,
  // a frozen item can no longer be moved into this batch. Start is not shown
  // until then, as what blocks it is listed in its place.
  const conflicts = useBatchConflicts(batch)

  const handleStartPreProcessingImages = (): void => {
    setStarting(true)
    startProjectMutation.mutate(batch.uid)
  }

  // TODO add count of items in project
  return (
    <>
      {conflicts.length === 0 && (
        <Grid size={{ xs: 4 }}>
          <Button
            disabled={starting || !canProcessImages}
            onClick={() => setConfirmOpen(true)}
          >
            Pre-process
          </Button>
          {confirmOpen && (
            <RemovedItemsDialog
              project={project}
              batch={batch}
              step="Pre-process"
              onConfirm={handleStartPreProcessingImages}
              onClose={() => setConfirmOpen(false)}
            />
          )}
        </Grid>
      )}
      {conflicts.length > 0 && (
        <Grid size={{ xs: 12 }}>
          <ConflictsAlert
            batch={batch}
            conflicts={conflicts}
            step="Pre-process"
            canDecide={canProcessImages}
          />
        </Grid>
      )}
    </>
  )
}

interface PreprocessImagesProgressProps {
  project: Project
  batch: Batch
}

function PreprocessImagesProgress({
  project,
  batch,
}: PreprocessImagesProgressProps): React.ReactElement {
  const rootSchema = useSchemaContext()
  const { showError } = useError()
  const imageSchema = Object.values(rootSchema.images)[0]
  const handleRetryAction = (image: Image): void => {
    itemApi.retry([image.uid]).catch((error) => {
      showError('Failed to retry image', error)
    })
  }

  const { edit: canProcessImages } = useProjectActions()
  const handleRetryEnabled = (image: Image): boolean => {
    return (
      canProcessImages &&
      (image.status === ImageStatus.DOWNLOADING_FAILED ||
        image.status === ImageStatus.PRE_PROCESSING_FAILED ||
        image.status === ImageStatus.POST_PROCESSING_FAILED)
    )
  }
  const handleImagesRetry = (imageUids: string[]): void => {
    itemApi.retry(imageUids).catch((error) => {
      showError('Failed to retry images', error)
    })
  }
  return (
    <Grid size={{ xs: 12 }}>
      <ImageTable
        project={project}
        batch={batch}
        imageSchema={imageSchema}
        actions={[
          {
            action: Action.RETRY,
            onAction: handleRetryAction,
            enabled: handleRetryEnabled,
          },
        ]}
        onRowsRetry={canProcessImages ? handleImagesRetry : undefined}
        refresh={batch.status === BatchStatus.IMAGE_PRE_PROCESSING}
      />
    </Grid>
  )
}
