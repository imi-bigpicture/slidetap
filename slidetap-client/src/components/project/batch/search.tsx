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

import { TabContext, TabList, TabPanel } from '@mui/lab'
import { Alert, Stack, Tab, TextField } from '@mui/material'
import Button from '@mui/material/Button'
import Dialog from '@mui/material/Dialog'
import DialogActions from '@mui/material/DialogActions'
import DialogContent from '@mui/material/DialogContent'
import DialogContentText from '@mui/material/DialogContentText'
import DialogTitle from '@mui/material/DialogTitle'
import Grid from '@mui/material/Grid'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import React, { useCallback, useState, type ReactElement } from 'react'
import { useProjectActions } from 'src/contexts/project_actions/project_actions_context'
import { Batch } from 'src/models/batch'
import { BatchStatus } from 'src/models/batch_status'
import batchApi from 'src/services/api/batch.api'
import { queryKeys } from 'src/services/query_keys'
import MetadataSearchItemsTable, {
  SEARCH_ITEMS_QUERY_KEY,
} from 'src/components/project/batch/metadata_search_items_table'
import ConflictsTable from 'src/components/project/batch/conflicts_table'
import { useBatchConflicts } from 'src/hooks/use_batch_conflicts'

const FILTER_FILE_EXTENSIONS = '.json, .xls, .xlsx'

interface SearchProps {
  batch: Batch
}

function Search({ batch }: SearchProps): ReactElement {
  const queryClient = useQueryClient()
  const [selectedFile, setSelectedFile] = useState<File | null>(null)
  const [dialogOpen, setDialogOpen] = React.useState(false)
  // Refused for a project on a root schema the metadata import does not support.
  const { edit: canSearch } = useProjectActions()
  // The search results that depend on items deleted in other batches, to be
  // restored or deleted before the batch is curated.
  const batchConflicts = useBatchConflicts(batch)
  const conflicts = batchConflicts.length
  // The tab the reader chose, if any. Until they choose, the conflicts are
  // shown while there are any. Forgotten when the conflicts appear or are all
  // decided, so that each of those shows what it is about.
  const [chosenTab, setChosenTab] = useState<string | null>(null)
  const [previousConflicts, setPreviousConflicts] = useState(conflicts)
  if (conflicts !== previousConflicts) {
    setPreviousConflicts(conflicts)
    if (conflicts === 0 || previousConflicts === 0) {
      setChosenTab(null)
    }
  }
  const tab = chosenTab ?? (conflicts > 0 ? 'conflicts' : 'results')
  const showConflicts = useCallback(() => setChosenTab('conflicts'), [])

  const handleFileChange = (e: React.FormEvent<HTMLInputElement>): void => {
    const files = (e.target as HTMLInputElement).files
    if (files == null || files.length === 0) return
    setSelectedFile(files[0])
  }

  const handleSubmit = (): void => {
    if (batch.status !== BatchStatus.INITIALIZED) {
      setDialogOpen(true)
    } else {
      submit()
    }
  }

  const submitMutation = useMutation({
    mutationFn: (data: { batchUid: string; file: File }) => {
      return batchApi.uploadBatchFile(data.batchUid, data.file)
    },
    onSuccess: (updatedBatch) => {
      queryClient.setQueryData(queryKeys.batch.detail(batch.uid), updatedBatch)
      // The rows the parse creates are what the table below shows; without this
      // it keeps showing the list from before the document was handed in.
      void queryClient.invalidateQueries({
        queryKey: SEARCH_ITEMS_QUERY_KEY(batch.uid),
      })
      void queryClient.invalidateQueries({
        queryKey: queryKeys.batch.conflicts(batch.uid),
      })
    },
  })

  function submit(): void {
    if (selectedFile === null) return
    submitMutation.mutate({ batchUid: batch.uid, file: selectedFile })
  }

  function handleDialogCancel(): void {
    setDialogOpen(false)
  }

  function handleDialogConfirm(): void {
    setDialogOpen(false)
    submit()
  }

  function getSelectedFileName(): string {
    if (selectedFile != null) {
      return selectedFile.name
    }
    return ''
  }

  return (
    <Grid container spacing={1} sx={{ justifyContent: 'flex-start', alignItems: 'flex-start' }}>
      {/* <Grid size={{ xs: 12 }}>
        <StepHeader title="Search" description="Parse search document" />
      </Grid> */}
      {conflicts > 0 && (
        <Grid size={{ xs: 12 }}>
          <Alert
            severity="warning"
            action={
              <Button color="inherit" size="small" onClick={showConflicts}>
                Show
              </Button>
            }
          >
            {`${conflicts} search result${
              conflicts === 1 ? ' depends' : 's depend'
            } on items deleted in other batches. Restore restores what a search result depends on, with the items that depend on it. Delete deletes the search result, and what it depends on stays deleted. A restored item moves into this batch, unless something in its own batch still depends on it.`}
          </Alert>
        </Grid>
      )}
      <Grid size={{ xs: 4 }}>
        <Stack spacing={1}>
          <Stack direction="row" spacing={1}>
            <TextField
              id="fileName"
              label="Filename"
              variant="standard"
              value={getSelectedFileName()}
              autoFocus
            />
            <Button component="label">
              Browse
              <input
                type="file"
                hidden
                accept={FILTER_FILE_EXTENSIONS}
                onChange={handleFileChange}
              />
            </Button>
          </Stack>
          <Button onClick={handleSubmit} disabled={!canSearch}>
            Parse
          </Button>
        </Stack>
      </Grid>
      <Grid size={{ xs: 12 }}>
        <TabContext value={tab}>
          <TabList onChange={(_, newValue) => setChosenTab(newValue as string)}>
            <Tab value="results" label="Search results" />
            <Tab value="conflicts" label={`Conflicts (${conflicts})`} />
          </TabList>
          <TabPanel value="results" keepMounted style={{ padding: 0 }}>
            <MetadataSearchItemsTable
              batchUid={batch.uid}
              conflicts={batchConflicts}
              onShowConflicts={showConflicts}
            />
          </TabPanel>
          <TabPanel value="conflicts" style={{ padding: 0 }}>
            <ConflictsTable
              batch={batch}
              conflicts={batchConflicts}
              canDecide={canSearch}
            />
          </TabPanel>
        </TabContext>
      </Grid>
      <Dialog
        open={dialogOpen}
        onClose={handleDialogCancel}
        aria-labelledby="alert-dialog-title"
        aria-describedby="alert-dialog-description"
      >
        <DialogTitle id="alert-dialog-title">Confirm upload</DialogTitle>
        <DialogContent>
          <DialogContentText id="alert-dialog-description">
            Uploading a new search document will remove existing items from the batch.
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button onClick={handleDialogCancel}>Cancel</Button>
          <Button onClick={handleDialogConfirm} autoFocus>
            Confirm
          </Button>
        </DialogActions>
      </Dialog>
    </Grid>
  )
}

export default Search
